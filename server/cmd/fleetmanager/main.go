// Command fleetmanager is the Fleet Manager Lambda (api.yaml x-internal).
//
// It runs once per invocation. Two things invoke it:
//   - an EventBridge rule every minute (a standard "Scheduled Event");
//   - the Directory Lambda, asynchronously, with
//     {"trigger": "directory", "reason": "SPARE_USED" | "NO_CAPACITY", "pin": "482193"}.
//
// Both do the same full pass; the payload is only logged. Run the Lambda with
// reserved concurrency 1 so passes never overlap.
//
// Outside Lambda (no AWS_LAMBDA_RUNTIME_API) it does one pass and prints the
// report, which is handy against DynamoDB Local or a lab account:
//
//	ASG_NAME=quiz-game-servers go run ./cmd/fleetmanager
//
// Environment:
//
//	ASG_NAME                      game server Auto Scaling group (required)
//	SERVERS_TABLE, GAMES_TABLE    DynamoDB table names (default Servers, Games)
//	SPARE_SERVERS                 K, empty servers to keep ready (default 1)
//	FRESH_SEC, DEAD_AFTER_SEC     heartbeat age for placement / for DEAD (30, 60)
//	CLAIM_TIMEOUT_SEC             unclaimed game expiry (600)
//	EMPTY_GRACE_SEC               empty time before scale-in (600)
//	BOOT_GRACE_SEC                time to register before replacement (600)
package main

import (
	"context"
	"encoding/json"
	"log"
	"log/slog"
	"os"
	"strconv"
	"time"

	"github.com/aws/aws-lambda-go/lambda"
	"github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/service/autoscaling"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/ec2"

	"github.com/patricknguyen0202/bsds-final-project/server/internal/fleet"
)

// event covers both invocation payloads. A scheduled event has source
// "aws.events"; the Directory sends trigger/reason/pin.
type event struct {
	Source  string `json:"source"`
	Trigger string `json:"trigger"`
	Reason  string `json:"reason"`
	Pin     string `json:"pin"`
}

func main() {
	logger := slog.New(slog.NewJSONHandler(os.Stdout, nil))

	asgName := os.Getenv("ASG_NAME")
	if asgName == "" {
		log.Fatal("ASG_NAME is required")
	}
	ctx := context.Background()
	awsCfg, err := config.LoadDefaultConfig(ctx, config.WithDefaultRegion("us-east-1"))
	if err != nil {
		log.Fatalf("load aws config: %v", err)
	}
	m := &fleet.Manager{
		Store:  fleet.NewDynamoStore(dynamodb.NewFromConfig(awsCfg), fleet.TablesFromEnv()),
		Scaler: fleet.NewASG(autoscaling.NewFromConfig(awsCfg), ec2.NewFromConfig(awsCfg), asgName),
		Config: configFromEnv(),
	}

	handle := func(ctx context.Context, raw json.RawMessage) (fleet.Report, error) {
		var ev event
		_ = json.Unmarshal(raw, &ev) // an unknown payload still triggers a pass
		trigger := ev.Trigger
		if trigger == "" && ev.Source == "aws.events" {
			trigger = "schedule"
		}
		start := time.Now()
		report, err := m.Run(ctx)
		attrs := []any{
			"trigger", trigger, "reason", ev.Reason, "pin", ev.Pin,
			"durationMs", time.Since(start).Milliseconds(), "report", report,
		}
		if err != nil {
			logger.Error("fleet run failed", append(attrs, "error", err.Error())...)
			return report, err
		}
		if len(report.Errors) > 0 {
			logger.Warn("fleet run finished with errors", attrs...)
		} else {
			logger.Info("fleet run", attrs...)
		}
		return report, nil
	}

	if os.Getenv("AWS_LAMBDA_RUNTIME_API") == "" {
		if _, err := handle(ctx, json.RawMessage(`{"trigger":"manual"}`)); err != nil {
			os.Exit(1)
		}
		return
	}
	lambda.Start(handle)
}

func configFromEnv() fleet.Config {
	c := fleet.DefaultConfig()
	c.Spare = envInt("SPARE_SERVERS", c.Spare)
	c.Fresh = envSec("FRESH_SEC", c.Fresh)
	c.DeadAfter = envSec("DEAD_AFTER_SEC", c.DeadAfter)
	c.ClaimTimeout = envSec("CLAIM_TIMEOUT_SEC", c.ClaimTimeout)
	c.EmptyGrace = envSec("EMPTY_GRACE_SEC", c.EmptyGrace)
	c.BootGrace = envSec("BOOT_GRACE_SEC", c.BootGrace)
	return c
}

func envInt(name string, def int) int {
	v := os.Getenv(name)
	if v == "" {
		return def
	}
	n, err := strconv.Atoi(v)
	if err != nil || n < 0 {
		log.Fatalf("%s=%q: want a non-negative integer", name, v)
	}
	return n
}

func envSec(name string, def time.Duration) time.Duration {
	return time.Duration(envInt(name, int(def/time.Second))) * time.Second
}
