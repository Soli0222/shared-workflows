"""Exercise the actual reconciliation script against main/master Git remotes.

Only OCI transport is stubbed; Git, Helm packaging/rendering, version bumping and
commit-back run for real, without registry credentials or network access.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / '.github/workflows'

# The stub answers like ghcr.io:
# - tags/list: CURL_TAGS_CODE (default 200) with the tags in CURL_TAGS (comma separated)
# - manifests/<version>: CURL_MANIFEST_CODE (default 200)
# The status code is printed only when the script asks for it with -w.
CURL_STUB = r'''#!/bin/bash
out="" write=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    -o) out="$2"; shift 2;;
    -w) write="$2"; shift 2;;
    -H|-u) shift 2;;
    -*) shift;;
    *) url="$1"; shift;;
  esac
done
case "$url" in
  *tags/list*)
    code="${CURL_TAGS_CODE:-200}"
    body=$(jq -cn --arg tags "${CURL_TAGS-0.1.0}" '{tags: ($tags | split(",") | map(select(length > 0)))}')
    ;;
  *manifests*) code="${CURL_MANIFEST_CODE:-200}"; body='{}';;
  *) code=200; body='{"token":"test"}';;
esac
if [[ -n "$out" ]]; then printf '%s' "$body" > "$out"; else printf '%s' "$body"; fi
[[ -n "$write" ]] && printf '%s' "$code"
exit 0
'''

HELM_STUB = '''#!/bin/bash
case "$1" in
  pull) while [[ "$1" != --untardir ]]; do shift; done; mkdir -p "$2"; tar xzf "$FIXTURE_CHART" -C "$2";;
  push) [[ -n "$HELM_PUSH_FAIL" ]] && { echo "push failed" >&2; exit 1; }; echo "push $*" >> "$HELM_PUSH_LOG";;
  show) exit 0;;
  template) [[ -n "$HELM_TEMPLATE_FAIL" ]] && { echo "template failed" >&2; exit 1; }; exec "$REAL_HELM" "$@";;
  *) exec "$REAL_HELM" "$@";;
esac
'''


def script():
    workflow = (WORKFLOWS / 'publish-chart.yaml').read_text()
    return textwrap.dedent(workflow.split('      - name: Reconcile\n', 1)[1].split('        run: |\n', 1)[1])


class ChartBumpInputTest(unittest.TestCase):
    def test_chart_bump_via_pr_is_optional_and_forwarded(self):
        for name in ['publish-chart', 'chart-release', 'release-pipeline', 'release-retry']:
            with self.subTest(workflow=name):
                workflow = json.loads(subprocess.check_output(
                    ['yq', '-o=json', '.', str(WORKFLOWS / f'{name}.yaml')], text=True))
                definition = workflow['on']['workflow_call']['inputs']['chart-bump-via-pr']
                self.assertEqual(definition['type'], 'boolean')
                self.assertIs(definition['required'], False)
                self.assertIs(definition['default'], False)
                expression = '${{ inputs.chart-bump-via-pr }}'
                if name == 'publish-chart':
                    step = next(s for s in workflow['jobs']['reconcile']['steps'] if s.get('id') == 'reconcile')
                    self.assertEqual(step['env']['CHART_BUMP_VIA_PR'], expression)
                else:
                    job = workflow['jobs']['publish-chart']
                    self.assertEqual(job['uses'], './.github/workflows/publish-chart.yaml')
                    self.assertEqual(job['with']['chart-bump-via-pr'], expression)


class ReconcileTest(unittest.TestCase):
    def reconcile(self, branch='main', required_value=False, reject_push=False, git_version='0.1.0',
                  change_template=False, **env_overrides):
        """Use sample-0.1.0 (appVersion 1.0.0) as the OCI fixture and reconcile Git at appVersion 1.0.1."""
        root = self.root

        def run(*args, cwd=root, **kwargs):
            try:
                return subprocess.check_output(args, cwd=cwd, text=True, stderr=subprocess.STDOUT, **kwargs)
            except subprocess.CalledProcessError as error:
                raise AssertionError(error.output) from error

        run('git', 'init', '--bare', '--initial-branch=' + branch, 'remote.git')
        run('git', 'clone', str(root / 'remote.git'), 'work')
        work = root / 'work'
        run('git', 'config', 'commit.gpgsign', 'false', cwd=work)
        run('git', 'config', 'user.name', 'test', cwd=work)
        run('git', 'config', 'user.email', 'test@example.com', cwd=work)
        chart = work / 'charts/sample'
        (chart / 'templates').mkdir(parents=True)
        (chart / 'Chart.yaml').write_text('apiVersion: v2\nname: sample\nversion: 0.1.0\nappVersion: "1.0.0"\n')
        pod = 'apiVersion: v1\nkind: Pod\nmetadata:\n  name: sample\n'
        if required_value:
            pod += '  labels:\n    required: {{ required "config.required is required" .Values.config.required | quote }}\n'
        pod += 'spec:\n  containers:\n    - name: sample\n      image: "example/sample:{{ .Chart.AppVersion }}"\n'
        (chart / 'templates/pod.yaml').write_text(pod)
        run('helm', 'package', str(chart), '--destination', str(root))
        (chart / 'Chart.yaml').write_text(
            f'apiVersion: v2\nname: sample\nversion: {git_version}\nappVersion: "1.0.1"\n')
        if change_template:
            (chart / 'templates/pod.yaml').write_text(pod.replace('name: sample\n', 'name: changed\n', 1))
        run('git', 'add', '.', cwd=work)
        run('git', 'commit', '-m', 'fix: update application', cwd=work)
        self.base_sha = run('git', 'rev-parse', 'HEAD', cwd=work).strip()
        run('git', 'push', 'origin', branch, cwd=work)
        if reject_push:
            # Stands in for a ruleset that rejects direct pushes to the default branch.
            hook = root / 'remote.git/hooks/pre-receive'
            hook.write_text('#!/bin/bash\ntouch push-attempted\necho "push declined due to repository rule violations" >&2\nexit 1\n')
            hook.chmod(0o755)

        bin_dir = root / 'bin'
        bin_dir.mkdir()
        for name, body in {'curl': CURL_STUB, 'docker': '#!/bin/bash\nexit 0\n', 'helm': HELM_STUB}.items():
            p = bin_dir / name
            p.write_text(body)
            p.chmod(0o755)

        # Keep the workflow's fixed temporary paths isolated in this fixture.
        fixture_script = script().replace('/tmp/chart-compare', str(root / 'compare')).replace('/tmp/dist', str(root / 'dist'))
        env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ['PATH'],
                   DEFAULT_BRANCH=branch, CHART_NAME_IN='', CHART_NAME_FROM_REPOSITORY='false',
                   CHART_DIR_IN='', CHART_BUMP_VIA_PR='false', OCI_REPO_IN='',
                   API_VERSIONS='', EXTRA_IMAGES='', TEMPLATE_SET='', REPOSITORY='owner/sample', OWNER='owner',
                   ACTOR='test', GITHUB_TOKEN='test', GITHUB_OUTPUT=str(root / 'outputs'),
                   REAL_HELM=shutil.which('helm'), FIXTURE_CHART=str(root / 'sample-0.1.0.tgz'),
                   HELM_PUSH_LOG=str(root / 'pushed.log'))
        env.update(env_overrides)
        proc = subprocess.run(['bash', '-c', fixture_script], cwd=work, env=env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        outputs = (root / 'outputs').read_text() if (root / 'outputs').exists() else ''
        pushed = (root / 'pushed.log').read_text() if (root / 'pushed.log').exists() else ''
        remote_chart = run('git', '--git-dir=' + str(root / 'remote.git'), 'show', f'{branch}:charts/sample/Chart.yaml')
        return proc, outputs, pushed, remote_chart

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def test_reconcile_and_commit_back_to_caller_branch(self):
        for branch in ['main', 'master']:
            with self.subTest(branch=branch):
                self.tearDown()
                self.setUp()
                proc, outputs, pushed, remote_chart = self.reconcile(branch)
                self.assertEqual(proc.returncode, 0, proc.stdout)
                self.assertIn('result=published', outputs, proc.stdout)
                self.assertIn('sample-0.1.1.tgz', pushed)
                self.assertIn('version: 0.1.1', remote_chart)
                self.assertIn('1.0.1', remote_chart)
                branches = subprocess.check_output(
                    ['git', '--git-dir=' + str(self.root / 'remote.git'), 'branch', '--format=%(refname:short)'], text=True)
                self.assertEqual(branches.strip(), branch)

    def test_missing_version_is_published_as_is(self):
        proc, outputs, pushed, remote_chart = self.reconcile(CURL_MANIFEST_CODE='404')
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn('result=published', outputs, proc.stdout)
        self.assertIn('sample-0.1.0.tgz', pushed)
        self.assertIn('version: 0.1.0', remote_chart)

    def test_pr_mode_defers_app_version_only_bump_on_protected_branch(self):
        for branch in ['main', 'master']:
            with self.subTest(branch=branch):
                self.tearDown()
                self.setUp()
                proc, outputs, pushed, remote_chart = self.reconcile(
                    branch, reject_push=True, CHART_BUMP_VIA_PR='true', HELM_TEMPLATE_FAIL='1')
                self.assertEqual(proc.returncode, 0, proc.stdout)
                self.assertEqual(outputs, 'result=deferred\nversion=\n')
                self.assertIn('awaiting a centrally created chart version PR', proc.stdout)
                self.assertNotIn('verifying the images', proc.stdout)
                self.assertEqual(pushed, '')
                self.assertIn('version: 0.1.0', remote_chart)
                self.assertFalse((self.root / 'remote.git/push-attempted').exists())
                for repo, ref in [('work', 'HEAD'), ('remote.git', f'refs/heads/{branch}')]:
                    sha = subprocess.check_output(
                        ['git', 'rev-parse', ref], cwd=self.root / repo, text=True)
                    self.assertEqual(sha.strip(), self.base_sha)
                status = subprocess.check_output(
                    ['git', 'status', '--porcelain'], cwd=self.root / 'work', text=True)
                self.assertEqual(status, '')

    def test_pr_mode_publishes_new_version_after_pr_merge(self):
        proc, outputs, pushed, remote_chart = self.reconcile(
            git_version='0.1.1', reject_push=True, CHART_BUMP_VIA_PR='true', CURL_MANIFEST_CODE='404')
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(outputs, 'result=published\nversion=0.1.1\n')
        self.assertIn('sample-0.1.1.tgz', pushed)
        self.assertIn('version: 0.1.1', remote_chart)

    def test_pr_mode_rejects_substantive_changes_to_an_existing_version(self):
        proc, outputs, pushed, _ = self.reconcile(change_template=True, CHART_BUMP_VIA_PR='true')
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertIn('already published with different contents', proc.stdout)
        self.assertEqual(outputs, '')
        self.assertEqual(pushed, '')

    def test_first_publish_of_a_new_package(self):
        # ghcr.io answers 403 (not 404) for a package that does not exist yet.
        proc, outputs, pushed, _ = self.reconcile(CURL_TAGS_CODE='403', CURL_TAGS='', CURL_MANIFEST_CODE='403')
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn('result=published', outputs, proc.stdout)
        self.assertIn('sample-0.1.0.tgz', pushed)

    def test_chart_name_can_be_normalized_from_repository(self):
        proc, outputs, pushed, _ = self.reconcile(
            CHART_NAME_FROM_REPOSITORY='true', REPOSITORY='owner/Sample'
        )
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn('chart=sample dir=charts/sample', proc.stdout)
        self.assertIn('result=published', outputs, proc.stdout)
        self.assertIn('sample-0.1.1.tgz', pushed)

    def test_explicit_chart_name_takes_precedence(self):
        proc, outputs, pushed, _ = self.reconcile(
            CHART_NAME_IN='sample', CHART_NAME_FROM_REPOSITORY='true',
            REPOSITORY='owner/different-name'
        )
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn('chart=sample dir=charts/sample', proc.stdout)
        self.assertIn('result=published', outputs, proc.stdout)
        self.assertIn('sample-0.1.1.tgz', pushed)

    def test_manifest_lookup_error_does_not_publish(self):
        # A registry error must not be taken as "not published", or an existing version is overwritten.
        for code in ['500', '403']:
            with self.subTest(code=code):
                self.tearDown()
                self.setUp()
                proc, outputs, pushed, remote_chart = self.reconcile(CURL_MANIFEST_CODE=code)
                self.assertNotEqual(proc.returncode, 0, proc.stdout)
                self.assertNotIn('result=published', outputs)
                self.assertEqual(pushed, '')
                self.assertIn('version: 0.1.0', remote_chart)

    def test_tags_list_error_does_not_publish(self):
        proc, outputs, pushed, _ = self.reconcile(CURL_TAGS_CODE='502')
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertNotIn('result=published', outputs)
        self.assertEqual(pushed, '')

    def test_push_failure_fails_the_run(self):
        proc, outputs, _, _ = self.reconcile(HELM_PUSH_FAIL='1')
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertNotIn('result=published', outputs)

    def test_rejected_push_without_branch_move_fails_at_once(self):
        proc, outputs, pushed, remote_chart = self.reconcile(reject_push=True)
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertIn('rejected although the branch has not moved', proc.stdout)
        self.assertNotIn('reconcile attempt 2', proc.stdout)
        self.assertNotIn('kept moving', proc.stdout)
        self.assertNotIn('result=published', outputs)
        self.assertEqual(pushed, '')
        self.assertIn('version: 0.1.0', remote_chart)

    def test_render_failure_does_not_skip_the_image_check(self):
        proc, outputs, pushed, remote_chart = self.reconcile(HELM_TEMPLATE_FAIL='1')
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertNotIn('result=published', outputs)
        self.assertEqual(pushed, '')
        self.assertIn('version: 0.1.0', remote_chart)

    def test_template_set_is_used_for_image_extraction(self):
        proc, outputs, pushed, _ = self.reconcile(required_value=True, TEMPLATE_SET='config.required=dummy')
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn('result=published', outputs, proc.stdout)
        self.assertIn('sample-0.1.1.tgz', pushed)


if __name__ == '__main__':
    unittest.main()
