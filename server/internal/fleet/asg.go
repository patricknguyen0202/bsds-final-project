package fleet

import (
	"context"
	"fmt"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/autoscaling"
	"github.com/aws/aws-sdk-go-v2/service/ec2"
)

// ErrGroupNotFound means ASG_NAME names no group: a configuration error.
var ErrGroupNotFound = fmt.Errorf("auto scaling group not found")

// ASG implements Scaler for one Auto Scaling group.
type ASG struct {
	asg  *autoscaling.Client
	ec2  *ec2.Client
	name string
}

// NewASG returns a Scaler for the named group.
func NewASG(asg *autoscaling.Client, ec2c *ec2.Client, name string) *ASG {
	return &ASG{asg: asg, ec2: ec2c, name: name}
}

// Describe returns the group's size limits and all its instances with their
// lifecycle state; Run decides which states count.
func (a *ASG) Describe(ctx context.Context) (Group, error) {
	out, err := a.asg.DescribeAutoScalingGroups(ctx, &autoscaling.DescribeAutoScalingGroupsInput{
		AutoScalingGroupNames: []string{a.name},
	})
	if err != nil {
		return Group{}, err
	}
	if len(out.AutoScalingGroups) != 1 {
		return Group{}, fmt.Errorf("%w: %q", ErrGroupNotFound, a.name)
	}
	g := out.AutoScalingGroups[0]
	group := Group{
		Name:    aws.ToString(g.AutoScalingGroupName),
		Desired: int(aws.ToInt32(g.DesiredCapacity)),
		Min:     int(aws.ToInt32(g.MinSize)),
		Max:     int(aws.ToInt32(g.MaxSize)),
	}
	for _, in := range g.Instances {
		group.Instances = append(group.Instances, Instance{ID: aws.ToString(in.InstanceId), State: string(in.LifecycleState)})
	}
	return group, nil
}

// LaunchTimes asks EC2, since the Auto Scaling API does not report them. Run
// only calls it for instances that have no Servers row.
func (a *ASG) LaunchTimes(ctx context.Context, ids []string) (map[string]time.Time, error) {
	out := map[string]time.Time{}
	pager := ec2.NewDescribeInstancesPaginator(a.ec2, &ec2.DescribeInstancesInput{InstanceIds: ids})
	for pager.HasMorePages() {
		page, err := pager.NextPage(ctx)
		if err != nil {
			return out, err
		}
		for _, res := range page.Reservations {
			for _, in := range res.Instances {
				out[aws.ToString(in.InstanceId)] = aws.ToTime(in.LaunchTime)
			}
		}
	}
	return out, nil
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
