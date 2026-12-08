package main

import (
	"encoding/json"
	"testing"

	"github.com/patricknguyen0202/bsds-final-project/server/internal/fleet"
)

func TestInvocationFollowsHandlingRule(t *testing.T) {
	yes := true
	cases := []struct {
		payload string
		trigger string
		reason  string
		pin     string
		dryRun  *bool
	}{
		{`{"source":"aws.events","detail-type":"Scheduled Event","time":"2026-12-06T20:00:00Z"}`, "scheduled", "", "", nil},
		{`{"trigger":"directory","reason":"SPARE_USED","pin":"482193"}`, "directory", "SPARE_USED", "482193", nil},
		{`{"trigger":"directory","reason":"NO_CAPACITY","pin":null}`, "directory", "NO_CAPACITY", "", nil},
		{`{"trigger":"directory","reason":"BOGUS"}`, "scheduled", "", "", nil},
		{`{"trigger":"manual","dryRun":true}`, "manual", "", "", &yes},
		{`{"trigger":"manual"}`, "manual", "", "", nil},
		{`"not an object"`, "scheduled", "", "", nil},
		{`{}`, "scheduled", "", "", nil},
	}
	for _, c := range cases {
		inv, pin := invocation(json.RawMessage(c.payload))
		if inv.Trigger != c.trigger || inv.Reason != c.reason || pin != c.pin ||
			(inv.DryRun == nil) != (c.dryRun == nil) || (inv.DryRun != nil && *inv.DryRun != *c.dryRun) {
			t.Errorf("%s -> %+v pin %q", c.payload, inv, pin)
		}
	}
}

func TestConfigFromEnv(t *testing.T) {
	t.Setenv("HEARTBEAT_DEAD_SEC", "45")
	t.Setenv("SCALE_IN_PER_RUN", "2")
	t.Setenv("DRY_RUN", "true")
	c, err := configFromEnv()
	if err != nil {
		t.Fatal(err)
	}
	want := fleet.DefaultConfig()
	want.HeartbeatDead = 45e9
	want.ScaleInPerRun = 2
	want.DryRun = true
	if c != want {
		t.Errorf("config = %+v, want %+v", c, want)
	}
	t.Setenv("SPARE_SERVERS", "-1")
	if _, err := configFromEnv(); err == nil {
		t.Error("accepted SPARE_SERVERS=-1")
	}
}
