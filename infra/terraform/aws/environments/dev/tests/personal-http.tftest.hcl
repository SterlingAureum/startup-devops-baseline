# Exercise the environment module counts without creating AWS resources.
mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }

  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
}

mock_provider "tls" {}

variables {
  enable_github_actions_runtime_identity = false
}

override_module {
  target = module.vpc
}

override_module {
  target = module.eks
  outputs = {
    cluster_name      = "fixture-eks"
    oidc_provider_arn = "arn:aws:iam::123456789012:oidc-provider/example.invalid"
    oidc_provider_url = "https://example.invalid"
  }
}

override_module {
  target = module.karpenter
}

override_module {
  target = module.fis
}

override_module {
  target = module.tls_dns
}

run "personal_http" {
  command = plan

  variables {
    database_mode      = "none"
    demo_endpoint_mode = "alb-http"
  }

  assert {
    condition     = length(module.tls_dns) == 0 && output.demo_api_hostname == null && output.route53_hosted_zone_id == null
    error_message = "The personal HTTP endpoint must not provision TLS or query a hosted zone."
  }
}
