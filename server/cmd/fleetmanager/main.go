// Command fleetmanager is the Fleet Manager Lambda (specs/fleet-manager.yaml).
//
// Every invocation runs one full reconcile. Triggers:
//   - scheduled: the EventBridge rule, every minute;
//   - directory: the Directory Lambda, asynchronously,
//     {"trigger":"directory","reason":"SPARE_USED"|"NO_CAPACITY","pin":"482193"};
//   - manual: {"trigger":"manual","dryRun":true} from `aws lambda invoke`.
//
// The payload is only logged, except the manual trigger's dryRun. A payload
// that matches none of these is treated as scheduled.
//
// Outside Lambda (no AWS_LAMBDA_RUNTIME_API) it runs once as a manual trigger
// and prints the summary, which is handy against DynamoDB Local or a lab
// account:
//
//	ASG_NAME=quiz-game-servers DRY_RUN=true go run ./cmd/fleetmanager
//
// Configuration (spec `configuration`): ASG_NAME (required), SERVERS_TABLE,
// GAMES_TABLE, GAMES_BY_SERVER_INDEX, GAMES_BY_STATUS_INDEX, SPARE_SERVERS,
// MAX_SERVERS, HEARTBEAT_DEAD_SEC, BOOT_TIMEOUT_SEC, EMPTY_BEFORE_DRAIN_SEC,
// CLAIM_TIMEOUT_SEC, SCALE_IN_PER_RUN, TERMINAL_TTL_SEC, DRY_RUN.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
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

// payload covers the three trigger schemas.
type payload struct {
	Source  string `json:"source"`
	Trigger string `json:"trigger"`
	Reason  string `json:"reason"`
	Pin     string `json:"pin"`
	DryRun  *bool  `json:"dryRun"`
}

// invocation maps a payload to a trigger per the spec's handlingRule.
func invocation(raw json.RawMessage) (fleet.Invocation, string) {
	var p payload
	if err := json.Unmarshal(raw, &p); err != nil {
		return fleet.Invocation{Trigger: fleet.TriggerScheduled}, ""
	}
	switch {
	case p.Trigger == fleet.TriggerDirectory && (p.Reason == "SPARE_USED" || p.Reason == "NO_CAPACITY"):
		return fleet.Invocation{Trigger: fleet.TriggerDirectory, Reason: p.Reason}, p.Pin
	case p.Trigger == fleet.TriggerManual:
		return fleet.Invocation{Trigger: fleet.TriggerManual, DryRun: p.DryRun}, ""
	default:
		return fleet.Invocation{Trigger: fleet.TriggerScheduled}, ""
	}
}

func main() {
	cfg, err := configFromEnv()
	if err != nil {
		log.Fatal(err)
	}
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
		Config: cfg,
	}

	handle := func(ctx context.Context, raw json.RawMessage) (fleet.RunSummary, error) {
		inv, pin := invocation(raw)
		start := time.Now()
		sum, err := m.Run(ctx, inv)
		logRun(sum, pin, time.Since(start), err)
		if errors.Is(err, fleet.ErrGroupNotFound) {
			return sum, err // configuration error: shows in the Lambda error metric
		}
		if err != nil {
			return sum, err // the fleet could not be read at all
		}
		return sum, nil
	}

	if os.Getenv("AWS_LAMBDA_RUNTIME_API") == "" {
		if _, err := handle(ctx, json.RawMessage(`{"trigger":"manual"}`)); err != nil {
			os.Exit(1)
		}
		return
	}
	lambda.Start(handle)
}

// logRun writes the summary as one JSON line: INFO, WARN when any action
// failed, ERROR when the run could not read the fleet. Outside a dry run the
// line also carries CloudWatch Embedded Metric Format fields (namespace
// Quiz/FleetManager), so CloudWatch turns it into metrics without API calls.
func logRun(sum fleet.RunSummary, pin string, took time.Duration, runErr error) {
	level := "INFO"
	if len(sum.Errors) > 0 {
		level = "WARN"
	}
	line := map[string]any{
		"level": level, "msg": "fleet manager run", "summary": sum, "durationMs": took.Milliseconds(),
	}
	if pin != "" {
		line["pin"] = pin
	}
	if runErr != nil {
		line["level"], line["error"] = "ERROR", runErr.Error()
	}
	if !sum.DryRun && runErr == nil {
		metrics := map[string]int{
			"ActiveServers":    sum.Fleet.ActiveEmpty + sum.Fleet.ActiveBusy,
			"EmptyServers":     sum.Fleet.ActiveEmpty,
			"BusyServers":      sum.Fleet.ActiveBusy,
			"PendingInstances": sum.Fleet.Pending,
			"DesiredCapacity":  sum.DesiredAfter,
			"ScaleOutCount":    max(0, sum.DesiredAfter-sum.DesiredBefore),
			"ScaleInCount":     sum.Count(fleet.ActTerminateDrained),
			"DeadServers":      sum.Count(fleet.ActMarkDead),
			"ExpiredGames":     sum.Count(fleet.ActExpireGame),
		}
		var defs []map[string]string
		for name, v := range metrics {
			line[name] = v
			defs = append(defs, map[string]string{"Name": name, "Unit": "Count"})
		}
		line["_aws"] = map[string]any{
			"Timestamp": time.Now().UnixMilli(),
			"CloudWatchMetrics": []map[string]any{{
				"Namespace": "Quiz/FleetManager", "Dimensions": [][]string{{}}, "Metrics": defs,
			}},
		}
	}
	out, err := json.Marshal(line)
	if err != nil {
		log.Printf("marshal run log: %v", err)
		return
	}
	fmt.Println(string(out))
}

func configFromEnv() (fleet.Config, error) {
	c := fleet.DefaultConfig()
	var err error
	intVar := func(name string, dst *int) {
		if v := os.Getenv(name); v != "" && err == nil {
			n, e := strconv.Atoi(v)
			if e != nil || n < 0 {
				err = fmt.Errorf("%s=%q: want a non-negative integer", name, v)
				return
			}
			*dst = n
		}
	}
	secVar := func(name string, dst *time.Duration) {
		n := int(*dst / time.Second)
		intVar(name, &n)
		*dst = time.Duration(n) * time.Second
	}
	intVar("SPARE_SERVERS", &c.Spare)
	intVar("MAX_SERVERS", &c.MaxServers)
	intVar("SCALE_IN_PER_RUN", &c.ScaleInPerRun)
	secVar("HEARTBEAT_DEAD_SEC", &c.HeartbeatDead)
	secVar("BOOT_TIMEOUT_SEC", &c.BootTimeout)
	secVar("EMPTY_BEFORE_DRAIN_SEC", &c.EmptyBeforeDrain)
	secVar("CLAIM_TIMEOUT_SEC", &c.ClaimTimeout)
	secVar("TERMINAL_TTL_SEC", &c.TerminalTTL)
	if v := os.Getenv("DRY_RUN"); v != "" && err == nil {
		c.DryRun, err = strconv.ParseBool(v)
		if err != nil {
			err = fmt.Errorf("DRY_RUN=%q: want true or false", v)
		}
	}
	return c, err
}
