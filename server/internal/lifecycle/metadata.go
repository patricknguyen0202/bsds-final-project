package lifecycle

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

const imdsBase = "http://169.254.169.254/latest"

// Instance is what the server learns about itself from EC2.
type Instance struct {
	ID       string
	PublicIP string
	AZ       string
}

// FetchInstance reads the instance ID, public IP and AZ from the EC2 instance
// metadata service, using IMDSv2 (a session token first, then the reads).
func FetchInstance(ctx context.Context) (Instance, error) {
	client := &http.Client{Timeout: 2 * time.Second}

	req, _ := http.NewRequestWithContext(ctx, http.MethodPut, imdsBase+"/api/token", nil)
	req.Header.Set("X-aws-ec2-metadata-token-ttl-seconds", "300")
	token, err := doText(client, req)
	if err != nil {
		return Instance{}, fmt.Errorf("imds token: %w", err)
	}

	get := func(path string) (string, error) {
		req, _ := http.NewRequestWithContext(ctx, http.MethodGet, imdsBase+"/meta-data/"+path, nil)
		req.Header.Set("X-aws-ec2-metadata-token", token)
		v, err := doText(client, req)
		if err != nil {
			return "", fmt.Errorf("imds %s: %w", path, err)
		}
		return v, nil
	}

	var in Instance
	if in.ID, err = get("instance-id"); err != nil {
		return Instance{}, err
	}
	if in.PublicIP, err = get("public-ipv4"); err != nil {
		return Instance{}, err
	}
	if in.AZ, err = get("placement/availability-zone"); err != nil {
		return Instance{}, err
	}
	return in, nil
}

func doText(client *http.Client, req *http.Request) (string, error) {
	resp, err := client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, 4096))
	if err != nil {
		return "", err
	}
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("status %d", resp.StatusCode)
	}
	return strings.TrimSpace(string(body)), nil
}
