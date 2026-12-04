package fleet

import (
	"context"
	"fmt"
	"strings"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/autoscaling"
	"github.com/aws/aws-sdk-go-v2/service/ec2"
)

// ASG implements Scaler for one Auto Scaling group. Launch times come from
// EC2, since the ASG API does not report them.
type ASG struct {
	asg  *autoscaling.Client
	ec2  *ec2.Client
	name string
}

// NewASG returns a Scaler for the named group.
func NewASG(asg *autoscaling.Client, ec2c *ec2.Client, name string) *ASG {
	return &ASG{asg: asg, ec2: ec2c, name: name}
}

// Describe returns the group's size limits and its instances that are not
// terminating or detaching.
func (a *ASG) Describe(ctx context.Context) (Group, error) {
	out, err := a.asg.DescribeAutoScalingGroups(ctx, &autoscaling.DescribeAutoScalingGroupsInput{
		AutoScalingGroupNames: []string{a.name},
	})
	if err != nil {
		return Group{}, err
	}
	if len(out.AutoScalingGroups) != 1 {
		return Group{}, fmt.Errorf("auto scaling group %q not found", a.name)
	}
	g := out.AutoScalingGroups[0]
	group := Group{
		Desired: int(aws.ToInt32(g.DesiredCapacity)),
		Min:     int(aws.ToInt32(g.MinSize)),
		Max:     int(aws.ToInt32(g.MaxSize)),
	}
	var ids []string
	for _, in := range g.Instances {
		state := string(in.LifecycleState)
		if strings.HasPrefix(state, "Terminat") || strings.HasPrefix(state, "Detach") {
			continue
		}
		group.Instances = append(group.Instances, Instance{ID: aws.ToString(in.InstanceId), State: state})
		ids = append(ids, aws.ToString(in.InstanceId))
	}
	if len(ids) == 0 {
		return group, nil
	}

	launched := map[string]Instance{}
	pager := ec2.NewDescribeInstancesPaginator(a.ec2, &ec2.DescribeInstancesInput{InstanceIds: ids})
	for pager.HasMorePages() {
		page, err := pager.NextPage(ctx)
		if err != nil {
			return Group{}, fmt.Errorf("describe instances: %w", err)
		}
		for _, res := range page.Reservations {
			for _, in := range res.Instances {
				launched[aws.ToString(in.InstanceId)] = Instance{LaunchedAt: aws.ToTime(in.LaunchTime)}
			}
		}
	}
	for i := range group.Instances {
		group.Instances[i].LaunchedAt = launched[group.Instances[i].ID].LaunchedAt
	}
	return group, nil
}

// SetDesired sets the desired capacity, ignoring cooldowns: the Fleet Manager
// is the only thing that scales this group.
func (a *ASG) SetDesired(ctx context.Context, n int) error {
	_, err := a.asg.SetDesiredCapacity(ctx, &autoscaling.SetDesiredCapacityInput{
		AutoScalingGroupName: aws.String(a.name),
		DesiredCapacity:      aws.Int32(int32(n)),
		HonorCooldown:        aws.Bool(false),
	})
	return err
}

// Terminate works on instances with scale-in protection, which every game
// server has.
func (a *ASG) Terminate(ctx context.Context, instanceID string, decrement bool) error {
	_, err := a.asg.TerminateInstanceInAutoScalingGroup(ctx, &autoscaling.TerminateInstanceInAutoScalingGroupInput{
		InstanceId:                     aws.String(instanceID),
		ShouldDecrementDesiredCapacity: aws.Bool(decrement),
	})
	return err
}
