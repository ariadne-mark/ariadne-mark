"""A pull request must not supply the script that judges it."""
from pathlib import Path
import re
import unittest

WORKFLOW = Path(__file__).resolve().parents[2] / '.github' / 'workflows' / 'scaffold.yml'


def jobs():
    text = WORKFLOW.read_text().split('\njobs:\n', 1)[1]
    parts = re.split(r'^  ([\w-]+):\n', text, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2]))


# The runtime image carries the tests without .github: nothing to check there.
if WORKFLOW.exists():
    class WorkflowTests(unittest.TestCase):
        def test_the_evidence_check_comes_from_the_base_branch(self):
            job = jobs()['review']
            self.assertIn('check_ec2_qualification.py', job)
            self.assertEqual(re.findall(r'^ +ref: (.+)$', job, re.M), ['${{ github.event.pull_request.base.sha }}'])
            # The revision being judged is still the head of the pull request.
            self.assertIn('EXPECTED_SHA: ${{ github.event.pull_request.head.sha }}', job)

        def test_pull_request_code_runs_without_secrets_or_the_owned_server(self):
            job = jobs()['pure-python']
            self.assertIn('pull_request.head.sha', job)
            self.assertIn('unittest discover', job)
            self.assertIn('runs-on: ubuntu-latest', job)
            self.assertIn('persist-credentials: false', job)
            for word in ('secrets.', 'github.token', 'write', 'ariadne-manual-qualified'):
                self.assertNotIn(word, job)

        def test_no_privileged_pull_request_trigger(self):
            self.assertNotIn('pull_request_target', WORKFLOW.read_text())


if __name__ == '__main__':
    unittest.main()
