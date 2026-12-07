// Command directory is the Directory Lambda (specs/directory-api.yaml), the
// single integration of the API Gateway HTTP API. It lists quizzes, places
// new games on a game server and looks up games by PIN.
//
// Configuration (spec x-runtime.environment): FLEET_MANAGER_FUNCTION
// (required), SERVERS_TABLE, GAMES_TABLE, QUIZZES_TABLE, RESULTS_TABLE,
// HEARTBEAT_FRESH_SEC, CLAIM_TIMEOUT_SEC, MAX_PLAYERS_LIMIT,
// DEFAULT_MAX_PLAYERS, NO_CAPACITY_RETRY_AFTER_SEC. A bad value stops the
// cold start.
package main

import (
	"context"
	"log"
	"os"
	"time"

	"github.com/aws/aws-lambda-go/lambda"
	"github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	awslambda "github.com/aws/aws-sdk-go-v2/service/lambda"

	"github.com/patricknguyen0202/bsds-final-project/server/internal/directory"
)

func main() {
	cfg, err := directory.ConfigFromEnv()
	if err != nil {
		log.Fatal(err)
	}
	// The clients are built once, so warm invocations reuse their connections.
	awsCfg, err := config.LoadDefaultConfig(context.Background(), config.WithDefaultRegion("us-east-1"))
	if err != nil {
		log.Fatalf("load aws config: %v", err)
	}
	h := &directory.Handler{
		Store:  directory.NewDynamoStore(dynamodb.NewFromConfig(awsCfg), cfg),
		Fleet:  directory.LambdaFleet{Client: awslambda.NewFromConfig(awsCfg), Function: cfg.FleetManagerFunction},
		Config: cfg,
		Now:    time.Now,
		NewPin: directory.NewPin,
		Sleep:  time.Sleep,
		Log:    os.Stdout,
	}
	lambda.Start(h.Handle)
}
