# GitHub OIDC Provider for CI/CD

A standalone [CDK](https://docs.aws.amazon.com/cdk/v2/guide/home.html) stack that creates an [IAM](https://docs.aws.amazon.com/IAM/latest/UserGuide/introduction.html) OIDC identity provider and role for GitHub Actions.
This lets CI workflows authenticate to AWS without long-lived access keys.

## Table of Contents

- [Overview](#overview)
- [What Gets Created](#what-gets-created)
- [Prerequisites](#prerequisites)
- [Quick Start](#quick-start)
- [Customizing the IAM Policy](#customizing-the-iam-policy)
- [Using with a Fork or Different Repo](#using-with-a-fork-or-different-repo)
- [Reusing an Existing OIDC Provider](#reusing-an-existing-oidc-provider)
- [Using the Role in Workflows](#using-the-role-in-workflows)
- [Files](#files)
- [Testing](#testing)
- [Tearing Down](#tearing-down)

## Overview

GitHub Actions can assume an AWS IAM role via OpenID Connect (OIDC) instead of storing AWS access keys as repository secrets. This is more secure because:

- No long-lived credentials to rotate or leak
- Permissions are scoped to the specific repository and branch
- AWS [CloudTrail](https://docs.aws.amazon.com/awscloudtrail/latest/userguide/cloudtrail-user-guide.html) logs show the GitHub repo and workflow that assumed the role

This stack is **standalone** — it does not depend on or affect the main GCO infrastructure stacks. You can deploy it independently in any AWS account.

## What Gets Created

1. **IAM OIDC Identity Provider** — trusts `token.actions.githubusercontent.com` (the GitHub OIDC issuer).
   An account can have only one provider for that issuer, and roles of other repositories may trust it, so the provider this stack creates is retained when the stack is deleted.
   If the account already has one, deploy with `github_oidc_provider_arn` and the stack creates none (see [Reusing an Existing OIDC Provider](#reusing-an-existing-oidc-provider)).
2. **IAM Role** — assumable only by GitHub Actions workflows from your repository.
   The trust policy restricts access to a specific GitHub repository subject prefix and branch; repositories created or transferred after July 15, 2026 use immutable owner and repository IDs in that prefix.
3. **IAM Policy** — attached to the role.
   By default grants only the read APIs used by the monthly dependency scan:
   [Bedrock](https://docs.aws.amazon.com/bedrock/latest/userguide/what-is-bedrock.html) model/profile discovery and model lifecycles, [EC2](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/concepts.html) Region and accelerator-catalog discovery,
   the public Region list behind the dashboard map's coordinate check (SSM public parameters),
   [EKS](https://docs.aws.amazon.com/eks/latest/userguide/what-is-eks.html) add-on and cluster-version discovery, ElastiCache Valkey engine versions,
   EMR release labels, RDS engine versions, the [AWS PCS](https://docs.aws.amazon.com/pcs/latest/userguide/what-is-service.html) node lifecycle script and AMI catalogs (listing the public `aws-pcs-repo-*` buckets, the public `/aws/service/pcs/ami` SSM tree and Amazon's sample AMIs), and [STS](https://docs.aws.amazon.com/STS/latest/APIReference/) caller identity.
   You can expand this for your own needs.

## Prerequisites

- Python 3.14+
- AWS CDK CLI available as `cdk` on `PATH`
- AWS credentials configured for the target account
- CDK bootstrapped in the target region: `cdk bootstrap aws://ACCOUNT_ID/REGION`

## Quick Start

```bash
# From the repository root
cd .github/oidc_provider

# Install dependencies
pip install -e "../../[cdk]"

# Verify GitHub's current repository subject prefix matches cdk.json.
# Repositories created or transferred after July 15, 2026 include immutable IDs.
gh api \
  repos/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/actions/oidc/customization/sub \
  --jq .sub_claim_prefix

# Deploy (uses your default AWS credentials and region)
cdk deploy GCOGitHubOIDCStack

# Note the role ARN from the stack output
# Add it as a GitHub Actions secret: GCO_CI_ROLE_ARN
```

The checked-in upstream `github_subject_prefix` is
`repo:aws-solutions-library-samples@109766924/global-capacity-orchestrator-on-aws@1219314144`.
GitHub moved this repository to the immutable format when it was transferred
after July 15, 2026. The role trust must match the API-reported prefix exactly;
a name-only trust policy fails with `sts:AssumeRoleWithWebIdentity` even when
`GCO_CI_ROLE_ARN` is correct. See GitHub's
[immutable subject claims](https://docs.github.com/en/actions/reference/security/oidc#immutable-subject-claims).

## Customizing the IAM Policy

The default policy in `policy.json` grants minimal read-only permissions for the dependency scan workflow:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "CIDependencyScan",
      "Effect": "Allow",
      "Action": [
        "bedrock:ListFoundationModels",
        "bedrock:GetFoundationModel",
        "bedrock:ListInferenceProfiles",
        "bedrock:GetInferenceProfile",
        "ec2:DescribeImages",
        "ec2:DescribeInstanceTypes",
        "ec2:DescribeRegions",
        "eks:DescribeAddonVersions",
        "eks:DescribeClusterVersions",
        "elasticache:DescribeCacheEngineVersions",
        "elasticmapreduce:ListReleaseLabels",
        "rds:DescribeDBEngineVersions",
        "ssm:GetParametersByPath",
        "sts:GetCallerIdentity"
      ],
      "Resource": "*"
    },
    {
      "Sid": "CIDependencyScanPcsRepo",
      "Effect": "Allow",
      "Action": [
        "s3:ListBucket"
      ],
      "Resource": "arn:aws:s3:::aws-pcs-repo-*"
    }
  ]
}
```

To add permissions (for example, to allow CI to deploy stacks or run integration tests against live infrastructure):

1. Edit `policy.json` to add the IAM actions you need
2. Redeploy from `.github/oidc_provider`: `cdk deploy GCOGitHubOIDCStack` from an environment with AWS credentials for the target account

Common additions:

| Use Case | Actions to Add |
|----------|---------------|
| CDK deploy from CI | `cloudformation:*`, `iam:*`, `eks:*`, `ec2:*`, `s3:*`, `lambda:*`, `logs:*`, `sqs:*`, `dynamodb:*`, `elasticloadbalancing:*`, `globalaccelerator:*`, `secretsmanager:*`, `ssm:*`, `ecr:*`, `efs:*` |
| [ECR](https://docs.aws.amazon.com/AmazonECR/latest/userguide/what-is-ecr.html) image push | `ecr:GetAuthorizationToken`, `ecr:BatchCheckLayerAvailability`, `ecr:PutImage`, `ecr:InitiateLayerUpload`, `ecr:UploadLayerPart`, `ecr:CompleteLayerUpload` |
| [S3](https://docs.aws.amazon.com/AmazonS3/latest/userguide/Welcome.html) artifact upload | `s3:PutObject`, `s3:GetObject`, `s3:ListBucket` |

## Using with a Fork or Different Repo

The trust policy restricts which GitHub repository can assume the role. By default it's set to `aws-solutions-library-samples/global-capacity-orchestrator-on-aws`.

To use with your fork, query the exact subject prefix GitHub issues for it:

```bash
gh api repos/your-org/your-repo/actions/oidc/customization/sub \
  --jq .sub_claim_prefix
```

Then edit `cdk.json` with both the human-readable repository and that exact
prefix:

```json
{
  "context": {
    "github_repo": "your-org/your-repo",
    "github_subject_prefix": "repo:your-org@OWNER_ID/your-repo@REPO_ID",
    "github_branch": "main"
  }
}
```

Older repositories can still report `repo:your-org/your-repo`; use exactly what
the API returns. Repositories created or transferred after July 15, 2026 report
the immutable `name@ID` form. The stack validates that the names in an immutable
prefix match `github_repo`, and refuses unresolved migration placeholders.

Then redeploy from `.github/oidc_provider`: `cdk deploy GCOGitHubOIDCStack`.

The default `github_branch` value is `"main"`, matching this upstream
repository. The dependency workflow itself runs only on
`github.event.repository.default_branch`, so a fork whose default branch is
named differently (for example, `trunk`) must set `github_branch` to that exact
name before deployment. Setting it to `"*"` is an explicit opt-in that allows
any branch or tag and should be reserved for a role whose permissions and
environment protections make that broader trust acceptable.

## Reusing an Existing OIDC Provider

IAM allows one OIDC provider per issuer URL in an account, so if the account
already has a `token.actions.githubusercontent.com` provider (created by
another stack, the console, or another repository's setup), creating a second
one fails. Point the stack at the existing provider instead:

```bash
aws iam list-open-id-connect-providers   # find the GitHub provider's ARN
cdk deploy GCOGitHubOIDCStack \
  -c github_oidc_provider_arn=arn:aws:iam::ACCOUNT_ID:oidc-provider/token.actions.githubusercontent.com
```

or set `github_oidc_provider_arn` in `cdk.json`. The stack then only creates the
role and its policy, and the role trusts that provider. Make sure the provider
lists `sts.amazonaws.com` as a client ID (audience); the trust policy requires
it.

If this stack created the provider, leave `github_oidc_provider_arn` unset.
Switching to it removes the provider from the stack; that is safe only after
the stack has been deployed by a version that retains the provider (this one).
A stack deployed by an earlier version deletes the provider when it leaves the
template, so redeploy once without the setting first.

## Using the Role in Workflows

After deploying, add the role ARN as a GitHub Actions secret (`GCO_CI_ROLE_ARN`), then use it in your workflow:

```yaml
permissions:
  id-token: write   # Required for OIDC
  contents: read

steps:
  - uses: aws-actions/configure-aws-credentials@dc15517bef6b1d2dbba9c6871a971c61ecfbc08e  # v6.3.2
    with:
      role-to-assume: ${{ secrets.GCO_CI_ROLE_ARN }}
      aws-region: us-east-1
```

## Files

| File | Description |
|------|-------------|
| `app.py` | CDK app entry point — instantiates the OIDC stack |
| `stack.py` | CDK stack definition — OIDC provider, IAM role, IAM policy |
| `policy.json` | IAM policy document attached to the role (edit this to change permissions) |
| `cdk.json` | CDK configuration — edit `github_repo`, `github_subject_prefix`, and `github_branch` here, and add `github_oidc_provider_arn` to reuse an existing provider |
| `README.md` | This file |

## Testing

From the repository root:

```bash
python -m pytest tests/test_oidc_stack.py -v
```

The tests verify:

- Stack synthesizes without errors
- OIDC provider is created with the correct issuer URL
- IAM role trust policy restricts to the correct GitHub repo
- Mutable and immutable GitHub subject prefixes synthesize correctly
- Immutable prefixes must carry numeric IDs and names matching `github_repo`
- IAM policy contains the complete read-only dependency-scan action set, including EC2 catalog discovery and the PCS catalog reads
- The `s3:ListBucket` grant stays scoped to the public `aws-pcs-repo-*` buckets
- Branch restriction works when specified
- Custom repo names are reflected in the trust policy
- The provider the stack creates is retained on delete and replacement
- `github_oidc_provider_arn` makes the role trust an existing provider without creating one, and must name the GitHub issuer

## Tearing Down

```bash
cd .github/oidc_provider
cdk destroy GCOGitHubOIDCStack
```

This removes the IAM role and policy. The OIDC provider stays in the account
whether this stack created it or reused an existing one, because roles of other
repositories may trust it. A stack deployed by an earlier version of this file
deletes the provider it created; redeploy it once before destroying. Delete the
provider yourself (`aws iam delete-open-id-connect-provider --open-id-connect-provider-arn ARN`)
only after checking that no other role trusts it.
