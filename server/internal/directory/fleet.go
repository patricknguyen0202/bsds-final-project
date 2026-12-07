package directory

import (
	"context"
	"encoding/json"
	"fmt"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/lambda"
	"github.com/aws/aws-sdk-go-v2/service/lambda/types"
)

// LambdaFleet invokes the Fleet Manager Lambda asynchronously with the
// directory trigger of specs/fleet-manager.yaml.
type LambdaFleet struct {
	Client   *lambda.Client
	Function string
}

// Notify sends {"trigger":"directory","reason":reason,"pin":pin}. The invoke
// gets its own 2 s timeout, detached from the request, so a slow invoke
// cannot hold the response for long and a finished request does not cancel it.
func (f LambdaFleet) Notify(ctx context.Context, reason string, pin *string) error {
	payload, _ := json.Marshal(struct { // a struct of strings always marshals
		Trigger string  `json:"trigger"`
		Reason  string  `json:"reason"`
		Pin     *string `json:"pin"`
	}{"directory", reason, pin})
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 2*time.Second)
	defer cancel()
	_, err := f.Client.Invoke(ctx, &lambda.InvokeInput{
		FunctionName:   aws.String(f.Function),
		InvocationType: types.InvocationTypeEvent,
		Payload:        payload,
	})
	if err != nil {
		return fmt.Errorf("invoke %s: %w", f.Function, err)
	}
	return nil
}
