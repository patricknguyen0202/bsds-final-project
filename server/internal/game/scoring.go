package game

import (
	"math"
	"sort"
)

// points is the score for a correct answer: round(1000 * (1 - responseMs / (2 * timeLimitMs))),
// kept between 0 and 1000. A wrong or missing answer scores 0 and does not call this.
func points(responseMs, timeLimitMs int) int {
	if timeLimitMs <= 0 {
		return 0
	}
	p := int(math.Round(1000 * (1 - float64(responseMs)/(2*float64(timeLimitMs)))))
	return min(max(p, 0), 1000)
}

// rankPlayers sorts players by score (highest first, then username ignoring
// case) and sets each player's rank with competition ranking: equal scores
// share a rank (1, 2, 2, 4).
func rankPlayers(players []*Player) {
	sort.Slice(players, func(i, j int) bool {
		if players[i].score != players[j].score {
			return players[i].score > players[j].score
		}
		return players[i].lower < players[j].lower
	})
	for i, p := range players {
		if i > 0 && p.score == players[i-1].score {
			p.rank = players[i-1].rank
		} else {
			p.rank = i + 1
		}
	}
}
