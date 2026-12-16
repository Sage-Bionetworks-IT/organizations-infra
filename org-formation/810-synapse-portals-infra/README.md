### Purpose of these templates
The templates in this folder host the Synapse portal web applications as static
single-page applications (SPAs). Each portal environment (e.g. `staging`, `prod`)
gets its own private S3 bucket and CloudFront distribution in the SageIT account.

Only a test portal (`testportal.synapse.org`) is set up at the moment.

### Architecture
[portal-site.yaml](./portal-site.yaml) creates, per stack:

- **S3 bucket** (`WebsiteBucket`) holding the built site. It is private: all
  public access is blocked, ACLs are disabled (`BucketOwnerEnforced`), and objects
  are encrypted with SSE-S3. The bucket is **retained** when the stack is deleted
  or the resource is replaced.
- **Origin Access Control** (`CloudFrontOAC`) and a **bucket policy** that only
  allows `s3:GetObject` from this stack's CloudFront distribution. The site is not
  reachable through S3 directly.
- **CloudFront distribution** (`Cloudfront`):
  - redirects HTTP to HTTPS, is IPv4 only, serves HTTP/2 and HTTP/3, compresses responses,
    and uses the AWS managed `CachingOptimized` cache policy.
  - serves `index.html` as the default root object.
  - **SPA routing:** 403 and 404 responses from S3 are rewritten to
    `/index.html` with status 200, so client-side routes (e.g. `/Explore/Studies`)
    load the app instead of returning an error. These error responses are cached
    for 60 seconds.

Stack outputs, exported as `<region>-<stack-name>-<output>`:

| Output               | Description                                   |
|----------------------|-----------------------------------------------|
| `CloudfrontId`       | Distribution ID (used for cache invalidation) |
| `CloudfrontEndpoint` | `https://<id>.cloudfront.net` URL             |
| `WebsiteBucket`      | Name of the bucket to upload the site into    |

### Parameters

| Parameter                  | Required | Description |
|----------------------------|----------|-------------|
| `DomainName`               | yes      | Portal domain, e.g. `testportal.synapse.org`. |
| `SubDomainName`            | yes      | Environment, e.g. `staging` or `prod`. Only used in the distribution comment; it does not create a host name. |
| `BucketName`               | yes      | Globally unique bucket name, `portal-<env>-<site>` (see [Naming](#naming)). |
| `AcmCertificateArn`        | yes      | ACM certificate in `us-east-1` that covers every name in `Aliases`. Ignored while `Aliases` is empty. |
| `Aliases`                  | no       | Comma-separated custom host names (CNAMEs) for the distribution. Leave empty until cutover (see [Cutover](#cutting-over-an-existing-portal)). |
| `ViewerRequestFunctionArn` | no       | ARN of a CloudFront Function run on viewer-request, for site-specific redirects or URI rewrites. |
| `PriceClass`               | no       | CloudFront price class. Defaults to `PriceClass_100` (North America and Europe). |
| `EnableSecurityHeaders`    | no       | `true` attaches the AWS managed `SecurityHeadersPolicy` (HSTS, X-Frame-Options, etc.). Defaults to `false`. |

### Naming
Stack and bucket names follow `portal-<env>-<domain with dots replaced by dashes>`,
e.g. `portal-staging-testportal-synapse-org`. Bucket names cannot contain dots.

The `portal-` prefix matters: the Synapse monorepo CI role's S3 access policies
in [650-identity-providers](../650-identity-providers/_tasks.yaml)
(`SynapseMonorepoBucketAccessPolicy` / `SynapseMonorepoFileAccessPolicy`) grant
access to `arn:aws:s3:::portal-*`. A bucket without the prefix cannot be deployed
to by the monorepo pipeline.

### Adding a portal
1. Request or import an ACM certificate in `us-east-1` in the SageIT account
   that covers the portal's host names. If you use DNS validation, add the
   validation records.
2. Add one `update-stacks` task per environment to [_tasks.yaml](./_tasks.yaml),
   following the existing `testportal` entries:
   ```yaml
   ProdExamplePortalSynapseOrg: # example.synapse.org
     Type: update-stacks
     Template: ./portal-site.yaml
     StackName: 'portal-prod-example-synapse-org'
     StackDescription: Setup bucket and distribution for example.synapse.org
     DefaultOrganizationBindingRegion: !Ref primaryRegion
     DefaultOrganizationBinding:
       Account: !Ref SageITAccount
     Parameters:
       DomainName: example.synapse.org
       SubDomainName: prod
       BucketName: 'portal-prod-example-synapse-org'
       AcmCertificateArn: 'arn:aws:acm:us-east-1:<account>:certificate/<id>'
       # Aliases: example.synapse.org   # set at cutover
   ```
3. Merge to `master`. CI deploys the stack.
4. Deploy the site build to the `WebsiteBucket` output, then invalidate the
   `CloudfrontId` output (see [Deploying site content](#deploying-site-content)).
5. Point DNS at the distribution once `Aliases` is set (see below).

### Cutting over an existing portal
A CloudFront host name can only be attached to one distribution at a time. To
replace an existing portal without downtime:

1. Deploy the new stack with `Aliases` empty. The distribution uses the default
   `*.cloudfront.net` certificate and is reachable only on its `CloudfrontEndpoint`.
2. Upload the site and test it on the `CloudfrontEndpoint` URL.
3. During the cutover window, remove the host name from the old distribution,
   then set `Aliases` on the new task and deploy. The distribution then uses
   `AcmCertificateArn` with SNI and TLS 1.2 (2021) as the minimum version.
4. Update the DNS `CNAME`/alias record to point to the new distribution's
   domain name.
5. Once traffic has moved, retire the old stack and bucket.

### Deploying site content
The site build is uploaded by the application's CI (the Synapse monorepo), not
by this repo. After every upload, invalidate the cache:

```bash
aws s3 sync ./dist s3://<WebsiteBucket> --delete
aws cloudfront create-invalidation --distribution-id <CloudfrontId> --paths '/*'
```

Because 403/404 responses are rewritten to `index.html`, a missing asset returns
the app shell with status 200 rather than an error. Keep this in mind when
debugging broken asset paths.

### Current deployments

| Task                         | Stack / bucket                          | Aliases                          |
|------------------------------|-----------------------------------------|----------------------------------|
| `StagingTestportalSynapseOrg`| `portal-staging-testportal-synapse-org` | `staging.testportal.synapse.org` |
| `ProdTestportalSynapseOrg`   | `portal-prod-testportal-synapse-org`    | none yet (pre-cutover)           |
