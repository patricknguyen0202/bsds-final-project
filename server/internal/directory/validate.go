package directory

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"regexp"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/aws/aws-lambda-go/events"
)

var (
	pinPattern = regexp.MustCompile(`^[0-9]{6}$`)
	errBody    = errors.New("body must be a JSON object")
)

// input holds a request's validated parameters. Only its route's fields are set.
type input struct {
	pin, quizID string
	limit       int
	startID     string // quizId of the ExclusiveStartKey decoded from nextToken
	maxPlayers  int
}

// parseRequest validates a request in the spec's order: path, then query,
// then body (x-conventions.validationOrder). It returns the first failure,
// whose message names the field, along with the fields already validated.
// An unknown route parses to an empty input.
func parseRequest(req events.APIGatewayV2HTTPRequest, cfg Config) (input, error) {
	var in input
	var err error
	q := req.QueryStringParameters
	switch req.RouteKey {
	case routeListQuizzes:
		if in.limit, err = parseLimit(q["limit"], 25); err != nil {
			return in, err
		}
		// nextToken is base64url of the JSON LastEvaluatedKey, {"quizId":{"S":"..."}}.
		if tok := q["nextToken"]; tok != "" {
			var key map[string]map[string]string
			raw, err := base64.RawURLEncoding.DecodeString(tok)
			if err == nil {
				err = json.Unmarshal(raw, &key)
			}
			id := key["quizId"]["S"]
			if err != nil || len(key) != 1 || len(key["quizId"]) != 1 || id == "" {
				return in, errors.New("nextToken is not a valid pagination token")
			}
			in.startID = id
		}

	case routeGetQuiz:
		id := req.PathParameters["quizId"]
		if err := checkQuizID(id); err != nil {
			return in, err
		}
		in.quizID = id

	case routeGetGame, routeGetResults:
		pin := req.PathParameters["pin"]
		if !pinPattern.MatchString(pin) {
			return in, errors.New("pin must be 6 digits")
		}
		in.pin = pin
		if req.RouteKey == routeGetResults {
			in.limit, err = parseLimit(q["limit"], 10)
		}

	case routeCreateGame:
		body := req.Body
		if req.IsBase64Encoded {
			b, err := base64.StdEncoding.DecodeString(body)
			if err != nil {
				return in, errBody
			}
			body = string(b)
		}
		// UseNumber keeps maxPlayers as written, so 400.0 and 4e2 are rejected.
		// A non-object fails to decode, except null, which leaves obj nil.
		dec := json.NewDecoder(strings.NewReader(body))
		dec.UseNumber()
		var obj map[string]any
		if dec.Decode(&obj) != nil || obj == nil || dec.Decode(new(any)) != io.EOF {
			return in, errBody
		}
		id, _ := obj["quizId"].(string)
		if err := checkQuizID(id); err != nil {
			return in, err
		}
		in.quizID = id
		in.maxPlayers = cfg.DefaultMaxPlayers
		if raw, ok := obj["maxPlayers"]; ok {
			num, _ := raw.(json.Number) // booleans, strings and null fail Atoi below
			n, err := strconv.Atoi(string(num))
			if err != nil || n < 1 || n > cfg.MaxPlayersLimit {
				return in, fmt.Errorf("maxPlayers must be an integer between 1 and %d", cfg.MaxPlayersLimit)
			}
			in.maxPlayers = n
		}
	}
	return in, err
}

// parseLimit reads a limit query parameter (api.yaml: 1 to 100). Absent or
// empty means def.
func parseLimit(s string, def int) (int, error) {
	if s == "" {
		return def, nil
	}
	n, err := strconv.Atoi(s)
	if err != nil || n < 1 || n > 100 {
		return 0, errors.New("limit must be an integer between 1 and 100")
	}
	return n, nil
}

// checkQuizID enforces api.yaml's 1 to 64 characters.
func checkQuizID(id string) error {
	if n := utf8.RuneCountInString(id); n < 1 || n > 64 {
		return errors.New("quizId must be a string of 1 to 64 characters")
	}
	return nil
}
