package game

// Server-to-client messages, in the formats of api.yaml components/schemas/Ws*.

type entry struct {
	Rank     int    `json:"rank"`
	Username string `json:"username"`
	Score    int    `json:"score"`
}

type claimedMsg struct {
	Type          string `json:"type"`
	ReqID         string `json:"reqId,omitempty"`
	Pin           string `json:"pin"`
	GameID        string `json:"gameId"`
	QuizTitle     string `json:"quizTitle"`
	QuestionCount int    `json:"questionCount"`
	MaxPlayers    int    `json:"maxPlayers"`
	Phase         string `json:"phase"`
	QIndex        *int   `json:"qIndex"` // null in LOBBY
	PlayerCount   int    `json:"playerCount"`
}

type joinedMsg struct {
	Type     string `json:"type"`
	ReqID    string `json:"reqId,omitempty"`
	Pin      string `json:"pin"`
	PlayerID string `json:"playerId"`
	Token    string `json:"token"`
	Username string `json:"username"`
}

type snapshotMsg struct {
	Type            string `json:"type"`
	ReqID           string `json:"reqId,omitempty"`
	Pin             string `json:"pin"`
	Username        string `json:"username"`
	Phase           string `json:"phase"`
	QuestionCount   int    `json:"questionCount"`
	QIndex          *int   `json:"qIndex"`
	TimeLeftMs      *int   `json:"timeLeftMs"`      // null outside QUESTION
	AnsweredCurrent bool   `json:"answeredCurrent"` // already answered the open question
	Score           int    `json:"score"`
	Rank            *int   `json:"rank"` // null before the first question closes
}

type lobbyMsg struct {
	Type           string `json:"type"`
	PlayerCount    int    `json:"playerCount"`
	ConnectedCount int    `json:"connectedCount"`
	MaxPlayers     int    `json:"maxPlayers"`
}

type questionMsg struct {
	Type          string `json:"type"`
	QIndex        int    `json:"qIndex"`
	QuestionCount int    `json:"questionCount"`
	TimeLimitMs   int    `json:"timeLimitMs"`
	SentAt        int64  `json:"sentAt"`
}

type hostQuestionMsg struct {
	Type          string   `json:"type"`
	QIndex        int      `json:"qIndex"`
	QuestionCount int      `json:"questionCount"`
	TimeLimitMs   int      `json:"timeLimitMs"`
	Text          string   `json:"text"`
	Options       []string `json:"options"`
}

type answerAckMsg struct {
	Type   string `json:"type"`
	ReqID  string `json:"reqId,omitempty"`
	QIndex int    `json:"qIndex"`
}

type progressMsg struct {
	Type       string `json:"type"`
	QIndex     int    `json:"qIndex"`
	Answered   int    `json:"answered"`
	Connected  int    `json:"connected"`
	TimeLeftMs int    `json:"timeLeftMs"`
}

type resultsMsg struct {
	Type         string  `json:"type"`
	QIndex       int     `json:"qIndex"`
	CorrectIndex int     `json:"correctIndex"`
	YourChoice   *int    `json:"yourChoice"` // null when the player did not answer
	Correct      bool    `json:"correct"`
	Points       int     `json:"points"`
	Score        int     `json:"score"`
	Rank         int     `json:"rank"`
	PlayerCount  int     `json:"playerCount"`
	Top5         []entry `json:"top5"`
}

type hostResultsMsg struct {
	Type           string  `json:"type"`
	QIndex         int     `json:"qIndex"`
	CorrectIndex   int     `json:"correctIndex"`
	Distribution   []int   `json:"distribution"`
	Answered       int     `json:"answered"`
	PlayerCount    int     `json:"playerCount"`
	Top5           []entry `json:"top5"`
	IsLastQuestion bool    `json:"isLastQuestion"`
	ClosedBy       string  `json:"closedBy"`
}

type finalMsg struct {
	Type        string  `json:"type"`
	Reason      string  `json:"reason"`
	Podium      []entry `json:"podium"`
	Leaderboard []entry `json:"leaderboard"`
	PlayerCount int     `json:"playerCount"`
	YourRank    *int    `json:"yourRank,omitempty"`
	YourScore   *int    `json:"yourScore,omitempty"`
}

// claimedMsg describes the game to the host. Call with g.mu held.
func (g *Game) claimedMsg(reqID string) claimedMsg {
	m := claimedMsg{Type: "claimed", ReqID: reqID, Pin: g.pin, GameID: g.gameID, QuizTitle: g.quizTitle,
		QuestionCount: len(g.questions), MaxPlayers: g.maxPlayers, Phase: g.phase, PlayerCount: len(g.players)}
	if g.phase == phaseQuestion || g.phase == phaseResults {
		q := g.qIndex
		m.QIndex = &q
	}
	return m
}

// hostQuestionMsg is the open question as the host sees it. Call with g.mu held.
func (g *Game) hostQuestionMsg() hostQuestionMsg {
	q := g.questions[g.qIndex]
	return hostQuestionMsg{Type: "host_question", QIndex: g.qIndex, QuestionCount: len(g.questions),
		TimeLimitMs: q.TimeLimitMs, Text: q.Text, Options: q.Options}
}
