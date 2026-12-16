## Purpose of these templates
The templates in this folder enable
[AWS Systems Manager](https://aws.amazon.com/systems-manager/)
in each account. Amazon Systems Manager is a secure end-to-end management solution for AWS cloud environments.
It is the operations hub for your AWS applications and resources, and is broken into four core feature groups:
* Operations Management
* Application Management
* Change Management
* Node Management

### Patch Manager

Patching is managed with
[AWS Systems Manager Quick Setup](https://docs.aws.amazon.com/systems-manager/latest/userguide/patch-manager-quick-setup.html)
(a Patch Manager patch policy). The policy is defined in `Patch-Manager-Quick-Setup.yaml` and deployed
by the `PatchManagerQuickSetup` task in `_tasks.yaml` to the organization management account in the
primary region. Quick Setup then applies the policy to the target accounts and regions.

#### Why the management account

The patch policy is deployed to the organization management account, not to the delegated
administrator account (`SysmanCentralAccount`) that hosts the other Systems Manager stacks. Quick Setup
patch policies are the Patch Manager feature that covers a whole organization, and AWS
[does not support the patch policy configuration type for a Quick Setup delegated administrator](https://docs.aws.amazon.com/systems-manager/latest/userguide/quick-setup-delegated-administrator.html).
Patch policies for an organization must be created and maintained in the management account. A delegated
administrator can run other Quick Setup configuration types, but not this one. This is why the
`PatchManagerQuickSetup` task binds to `MasterAccount`.


#### What gets patched, and when

| Setting | Value | Defined by |
|---|---|---|
| Targets | Organizational units in `TargetOrganizationalUnits` (default: the organization root `r-yv14`) | template parameter |
| Regions | `TargetRegions` (default: `us-east-1`) | template parameter |
| Scan | Daily at 01:00 UTC | `ConfigurationOptionsScanValue` |
| Install | First Saturday of the month at 02:00 UTC | `ConfigurationOptionsInstallValue` |
| Reboot | Reboot if needed after installing | `RebootOption` |
| Rate control | 10% concurrency, 10% error threshold | `RateControlConcurrency`, `RateControlErrorThreshold` |

Instances are patched only if they are managed by Systems Manager (SSM Agent running, instance profile
allowing SSM, and a network path to SSM). Unmanaged instances are not scanned or patched.

#### Which patches are approved

A patch is installed only if the patch baseline for the instance's operating system approves it. Quick
Setup is configured with `PatchBaselineUseDefault: custom`, so **every operating system must have a
baseline listed in `SelectedPatchBaselines`**. If one is missing, scans on that OS fail with
`No Baseline Overrides for <OS> provided`.

Security-only baselines (created by `Patch-Manager-Quick-Setup.yaml`):

| Operating system | Baseline | Approved patches |
|---|---|---|
| Amazon Linux, Amazon Linux 2, Amazon Linux 2023 | `org-security-only-amazonlinux*` | `CLASSIFICATION = Security` |
| CentOS, Oracle Linux, RHEL, Rocky Linux, AlmaLinux, SUSE | `org-security-only-<os>` | `CLASSIFICATION = Security` |
| Windows | `org-security-only-windows` | `CLASSIFICATION = SecurityUpdates` |

All of these use `ApproveAfterDays: 0` and `EnableNonSecurity: false`.

AWS-provided default baselines (not security-only):

| Operating system | Baseline | Approved patches |
|---|---|---|
| Ubuntu, Debian, Raspbian | `AWS-<OS>DefaultPatchBaseline` | All priorities (Required through Extra), approved 7 days after release |
| macOS | `AWS-MacOSDefaultPatchBaseline` | All classifications (`softwareupdate`, `installer`, `brew`, `brew_cask`), approved 7 days after release |

#### Reasoning

* **Security patches only.** Security fixes close known vulnerabilities, so they are the patches we
  must apply on a predictable schedule. Feature and bug-fix updates carry more risk of changing
  behavior and forcing reboots on production workloads, so they are left to the application owners.
* **No approval delay (`ApproveAfterDays: 0`).** A security patch is approved as soon as the vendor
  publishes it. The install step is what limits the rollout: patches are installed only on the first
  Saturday of the month, so the real delay is bounded by the monthly window, not by an approval delay.
* **Daily scan, monthly install.** Scanning daily keeps the compliance data in Patch Manager current
  and shows which instances are missing security patches between install windows. Installing
  monthly at 02:00 UTC on a Saturday limits reboots to a predictable, low-traffic time.
* **Rate control at 10%.** Instances are patched in small batches, and the run stops if more than 10%
  of targets fail, so a bad patch does not take down a whole fleet at once.
* **A baseline for every OS.** Operating systems we do not expect to run still need a baseline, or
  the scan fails the moment such an instance appears in a target account.

#### Limitations

* **Ubuntu, Debian, Raspbian and macOS are not security-only.** Patch Manager cannot filter Ubuntu,
  Debian or Raspbian patches by security classification (only by priority, product and severity), so
  the AWS defaults apply and approve all package updates.
* **Windows.** Only the `SecurityUpdates` classification is approved. `CriticalUpdates`,
  `UpdateRollups` and other classifications are not. Check the compliance reports to confirm that the
  monthly cumulative updates appear as `SecurityUpdates`.
* **Classification depends on vendor metadata.** An update is treated as a security patch only if the
  vendor's repository marks it that way. A security fix shipped without that metadata is not installed.


### Script Execution

This folder contain the automation required to run a given script on appropriately tagged EC2 instances on a schedule.
Its primary application is to run the script that installs the Stack Armor monitoring agent on a set of target EC2s
but it's general enough that it can be used to run other scripts on other machines.  It allows passing in script
parameters as key-value pairs.  In each pair the 'value' is the name of a secure SSM parameter which is then
retrieved, paired with the key and passed along to the script as an environment variable. E.g., if we pass in "foo:/my/param"
and if SSM parameter store contains the secure, encrypted value "bar" for the parameter named "/my/param", then the environment
variable "foo=bar" will be passed along to the script.

WARNING: This automation depends upon EC2 instances being appropriately tagged and will not work if the tags
are absent. A likely approach is to specify the tags in the CloudFormation template that deploys the target instances.

### Deployments

The templates for setting up the AWS system manager are deployed
using org-formation.
