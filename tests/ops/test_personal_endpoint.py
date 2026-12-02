import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/ops"))
import aws_destroy
import aws_standard_demo


class PersonalEndpointTests(unittest.TestCase):
    def test_http_endpoint_checks_live_alb_and_skips_dns_for_deploy_and_destroy(self):
        out = {"demo_endpoint_mode": "alb-http", "vpc_id": "vpc-demo"}
        g = Mock()
        name = "example.elb.amazonaws.com"
        g.obj.return_value = {"spec": {"rules": [{"http": {}}]},
                              "status": {"loadBalancer": {"ingress": [{"hostname": name}]}}}
        g.until.side_effect = lambda label, check: check()
        g.aws.return_value = json.dumps({"LoadBalancers": [
            {"DNSName": name, "VpcId": "vpc-demo", "Type": "application", "Scheme": "internet-facing"}]})
        with redirect_stdout(io.StringIO()) as log:
            aws_standard_demo.reconcile_dns(g, out)
        self.assertIn("http://" + name + "/version", log.getvalue())
        self.assertIsNone(aws_destroy.dns_record(g, out))
        g.aws.assert_called_once_with("elbv2", "describe-load-balancers")
