# Local Zone Capacity

An [AWS Local Zone](https://aws.amazon.com/about-aws/global-infrastructure/localzones/) extends a Region into a metro area with its own EC2 capacity.
GCO can add a Local Zone's instances to the Region's cluster: EKS Auto Mode launches nodes in the zone while the control plane and every GCO service stay in the Region.
Use it when the Region's Availability Zones do not have the capacity a job needs, for example an instance family only some Local Zones offer, or a Capacity Block sold in a Local Zone.

Local Zone capacity is opt-in twice over:

- **Per deployment.** Nothing changes until cdk.json `local_zones` names a zone.
- **Per workload.** Every Local Zone node carries a `gco.aws/local-zone` taint, so a pod runs there only when it is submitted with `--local-zone` or `--allow-local-zones`.
  Work that opts in to neither keeps running in the Region's Availability Zones, with its latency to the Region's services unchanged.

## Table of Contents

- [Zones that work](#zones-that-work)
- [Turn on a Local Zone](#turn-on-a-local-zone)
- [What a zone gets](#what-a-zone-gets)
- [Send work to a Local Zone](#send-work-to-a-local-zone)
- [Capacity Blocks in a Local Zone](#capacity-blocks-in-a-local-zone)
- [Latency and cost](#latency-and-cost)
- [Remove a zone](#remove-a-zone)
- [Opting in and the VPC](#opting-in-and-the-vpc)

## Zones that work

EKS Auto Mode gives every node gp3 EBS volumes and has no setting for another volume type, so it can only launch nodes in a Local Zone that offers gp3 ([Deploy EKS Auto Mode nodes onto Local Zones](https://docs.aws.amazon.com/eks/latest/userguide/auto-local-zone.html)).
A zone also needs an instance type that one of its NodePools launches.
What each zone offers changes over time, so ask EC2 instead of relying on a list:

```bash
gco stacks local-zones list -r us-west-2
gco stacks local-zones check us-west-2-lax-1a us-west-2-lax-1b
gco stacks local-zones check us-west-2-lax-1b -i g7e.4xlarge
```

`list` shows every Local Zone of a Region with its zone group, opt-in status, gp3 support and instance families.
`check` runs these checks on each zone it is given:

| Check | Passes when |
|-------|-------------|
| `zone` | The name is a Local Zone of its Region, not a Wavelength Zone. |
| `region` | The Region is in `deployment_regions.regional`; otherwise the check warns. |
| `cidr` | The subnet from `--cidr` or cdk.json is a /17 to /28 network inside `10.0.128.0/17` that overlaps no other zone's. |
| `opt_in` | The account is opted in to the zone's group. |
| `gp3` | A `CreateVolume` dry run for a gp3 volume in the zone would succeed. |
| `node_pools` | The zone offers an instance type that its CPU NodePool (c, m and r instances) or its GPU NodePool (NVIDIA GPUs on x86) launches. The check warns when only one of the two pools can launch anything. |
| `instance_type:<type>` | With `-i`, the zone offers the type and one of its NodePools launches it. |

A zone is `not-ready` when any check failed.
It is `ready` when nothing failed and `zone`, `opt_in`, `gp3` and `node_pools` passed (a warning counts as a pass), and `unconfirmed` when one of those four could not be answered.
`check` exits 0 only when every zone is ready, and `gco -o json stacks local-zones check <zone>...` prints each zone's findings and verdict for scripts.

EC2 reports a zone's volume types and instance types only to accounts opted in to the zone's group, and for a few minutes after an opt-in it still answers as if the account were not.
Until then `gp3`, `node_pools` and `instance_type` read `unknown`, and the [AWS Local Zones features page](https://aws.amazon.com/about-aws/global-infrastructure/localzones/features/) is the only source for what a zone offers.
`gco stacks local-zones add` opts the account in and then runs the checks again (see [Turn on a Local Zone](#turn-on-a-local-zone)).

The AWS CLI gives the same answers:

```bash
# A Region's Local Zones, their zone groups and the account's opt-in status
aws ec2 describe-availability-zones --region us-west-2 --all-availability-zones \
  --filters Name=zone-type,Values=local-zone \
  --query 'AvailabilityZones[].[ZoneName,GroupName,OptInStatus]' --output table

# gp3: DryRunOperation means the zone offers it, VolumeTypeNotAvailableInZone means it
# does not, and InvalidZone.NotFound means the account is not opted in to the zone
aws ec2 create-volume --region us-west-2 --availability-zone us-west-2-lax-1a \
  --volume-type gp3 --size 1 --dry-run

# The instance types the zone offers
aws ec2 describe-instance-type-offerings --region us-west-2 --location-type availability-zone \
  --filters Name=location,Values=us-west-2-lax-1a \
  --query 'InstanceTypeOfferings[].InstanceType' --output text
```

A dry run creates nothing, but IAM still authorizes it, so the `gp3` check needs `ec2:CreateVolume` and reads `unknown` without it.
The other checks need `ec2:DescribeAvailabilityZones`, `ec2:DescribeInstanceTypeOfferings` and `ec2:DescribeInstanceTypes`, and the opt-in needs `ec2:ModifyAvailabilityZoneGroup`.
To find Local Zones that sell Capacity Blocks for ML, see [Capacity Blocks in a Local Zone](#capacity-blocks-in-a-local-zone).

## Turn on a Local Zone

```bash
gco stacks local-zones check us-west-2-lax-1a
gco stacks local-zones add us-west-2-lax-1a
gco stacks deploy-all -y
```

`add` needs the zone's Region in `deployment_regions.regional`, and runs the [checks](#zones-that-work) first, refusing a zone that fails one.
When the account is not opted in to the zone's group (`us-west-2-lax-1` holds both Los Angeles zones), `add` opts it in after asking.
The opt-in applies to the whole account and to every zone of the group, and only an AWS Support case can turn it off again.
`add` then waits up to five minutes for EC2 to answer for the zone and runs the checks again.
A zone that fails them now, for example one without gp3, is refused with the account left opted in, because EC2 could not tell before the opt-in.
If EC2 still has not answered, `add` writes the zone with a warning to run `check` again later; the synth's own gp3 check still stops a zone without gp3 before it deploys.
`add` then writes the zone with a free /20 of `10.0.128.0/17` and sets `enabled`:

```json
"local_zones": {
  "enabled": true,
  "zones": [
    {"zone": "us-west-2-lax-1a", "cidr": "10.0.240.0/20"}
  ]
}
```

The synth checks the block: Local Zone names, each listed once, in a Region GCO deploys, with CIDRs that are /17 to /28 networks inside `10.0.128.0/17` and overlap no other zone's.
`10.0.128.0/17` is the half of the regional VPC's `10.0.0.0/16` that the Availability Zone subnets never use.
A credentialed synth also asks EC2 whether each zone exists, whether the account is opted in, and whether the zone offers gp3, so a deploy cannot fail minutes in for the first two reasons or leave NodePools that never get a node for the third.
When the gp3 dry run cannot be answered (for example without `ec2:CreateVolume`), the synth warns instead of failing.

## What a zone gets

For each zone, the regional stack and the kubectl applier create:

- **A private subnet** with the zone's CIDR.
  It sits outside the VPC's subnet groups, so nothing that selects the VPC's private subnets uses it: not the EKS control plane, which refuses Local Zone subnets, and not the in-VPC Lambda functions, file systems or databases.
  Its internet traffic goes through the Region's first NAT gateway, because most Local Zones have none, and its route table carries the VPC's S3 and DynamoDB gateway endpoints, so that traffic skips the NAT gateway.
- **An EKS Auto Mode NodeClass**, `local-zone-<zone>`, which launches nodes into that subnet only, with the cluster's node role and security group.
- **Two NodePools** on it, rendered into [`48-nodepool-local-zones.yaml`](../lambda/kubectl-applier-simple/manifests/48-nodepool-local-zones.yaml):
  `local-zone-<zone>-cpu`, with the c, m and r categories of `cpu-general-pool`, and `local-zone-<zone>-gpu`, with any NVIDIA GPU instance the zone offers and the `nvidia.com/gpu` taint.
  Their nodes carry the label and the taint `gco.aws/local-zone=<zone>:NoSchedule`, and the same `workload-type` labels as the Region's pools, so a manifest written for those pools fits these too.

The node agents (the EKS add-ons' DaemonSets, node-exporter, the DCGM exporter and the EFA device plugin) tolerate the taint, so logs, metrics and storage drivers work on Local Zone nodes as on any other.

## Send work to a Local Zone

Two options on every submit command (`gco jobs submit`, `submit-direct`, `submit-sqs`, `submit-queue` and `gco queue submit`) opt a workload in:

```bash
gco jobs submit-sqs train.yaml --local-zone us-west-2-lax-1a     # only in that zone
gco jobs submit-sqs train.yaml -r us-west-2 --allow-local-zones  # the Region first
```

- **`--local-zone <zone>`** pins every pod to the zone: it adds the `topology.kubernetes.io/zone: <zone>` node selector and a toleration for that zone's taint.
  The zone's name gives the Region, so `--region` can be left out, and a different `--region` is refused.
  So is a zone that `cdk.json` `local_zones` does not deploy (not listed, or the block disabled), because no node could ever run the pods: a zone that [`remove`](#remove-a-zone) took out, for example.
  Outside a checkout there is no `cdk.json` to check, and the zone is not checked.
- **`--allow-local-zones`** lets the pods overflow into the Region's Local Zones: it tolerates every zone's taint and adds a preferred node affinity for nodes without the `gco.aws/local-zone` label.
  The scheduler places a pod on a Region node when one has room, and Karpenter treats the preference as required until no Region NodePool can launch a node for the pod (for example, every instance type it allows is out of capacity), and only then launches one in a Local Zone.

Both options apply to the Jobs, CronJobs, Pods, Deployments, StatefulSets and DaemonSets in the manifest, and are refused for a TrainJob, whose pods its training runtime creates.
The MCP server's submit tools take the same two options (`local_zone`, `allow_local_zones`).
A manifest can also opt in by itself, with the toleration and the selector these options add:

```yaml
spec:
  template:
    spec:
      nodeSelector:
        topology.kubernetes.io/zone: us-west-2-lax-1a
      tolerations:
        - key: gco.aws/local-zone
          operator: Equal
          value: us-west-2-lax-1a
          effect: NoSchedule
```

`gco inference deploy --allow-local-zones` gives an inference endpoint's model pods the same overflow behavior in each target Region.
With `--gpu-type`, the pods prefer that type in the Region first, then any type in the Region, then that type in a Local Zone.

## Capacity Blocks in a Local Zone

Some Capacity Blocks for ML are sold only in a Local Zone.
`gco capacity find-blocks` lists offerings in the Region's Availability Zones and in the Local Zones the account is opted in to.
To see the blocks on sale in every Local Zone of a Region before opting in, ask EC2 for all zones; the `--all-availability-zones` flag needs a current AWS CLI v2, and older versions reject it as an unknown option:

```bash
aws ec2 describe-capacity-block-offerings --region us-east-1 --instance-type p5.48xlarge \
  --instance-count 1 --capacity-duration-hours 24 --all-availability-zones \
  --query 'CapacityBlockOfferings[].[AvailabilityZone,StartDate,UpfrontFee]' --output table
```

An offering in a zone named like `us-east-1-atl-2a` is sold in a Local Zone.
Add the zone first, then buy the block (`gco capacity reserve`) and create its NodePool:

```bash
gco nodepools create-capacity-block -n atl-p5 -r us-east-1 -c cr-0123456789abcdef0 -i p5.48xlarge
```

For a reservation in a Local Zone, `gco nodepools create-capacity-block` and `create-odcr` give the NodeClass the zone's subnet, and its nodes the zone's taint and label, so the jobs bought for them are submitted with `--local-zone`.
They refuse a reservation in a Local Zone the cluster has no subnet in.

## Latency and cost

Only opted-in work is affected, and for it:

- **Requests enter through the Region.** Global Accelerator does not accept load balancers in a Local Zone as endpoints ([endpoint requirements](https://docs.aws.amazon.com/global-accelerator/latest/dg/about-endpoints-caveats.html)), so GCO's inference endpoint, API and services stay in the Region, and a request to a model pod in a Local Zone crosses the zone's link to the Region and back.
- **Data stays in the Region.** EFS, FSx for Lustre, Valkey, Aurora and S3 are reached across the same link, and image pulls and other internet traffic leave through the Region's NAT gateway.
  Traffic between a Local Zone and its Region is billed as data transfer.
- **Instances cost what the zone charges**, which can differ from the Region's prices.

## Remove a zone

```bash
gco stacks local-zones remove us-west-2-lax-1a
gco stacks deploy-all -y
```

During the deploy, the zone's drain resource deletes its NodePools, waits up to ten minutes for Auto Mode to drain and terminate their nodes, and deletes its NodeClass; CloudFormation then deletes the subnet.
Pods still running in the zone are evicted.
The account stays opted in to the zone's group.

## Opting in and the VPC

CDK builds the VPC from the zones EC2 lists for the account, and that list includes every Local Zone the account is opted in to.
The regional and analytics VPCs keep Local Zones out of it, so opting in changes neither.
A release without this rule adds an opted-in zone to the regional VPC the next time its synth looks the zones up afresh (a new checkout, or a deleted `cdk.context.json`).
The zone then gets a public and a private subnet, every existing private subnet moves to the next /24 (CDK numbers them after the public ones), which CloudFormation can only do by replacing them, and EKS is handed the zone's subnet as a control-plane subnet, so the update fails.
Deploy a release with this rule before you opt the account in to a Local Zone in a Region GCO runs in.
