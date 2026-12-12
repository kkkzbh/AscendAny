package recommendation

import (
	"context"
	"encoding/json"
	"os"
	"testing"

	"github.com/kkkzbh/AscendAny/backend/internal/pintia"
)

func TestExternalTrainerCatalogCoverage(t *testing.T) {
	snapshotPath := os.Getenv("ASCENDANY_TRAINER_SNAPSHOT")
	catalogPath := os.Getenv("ASCENDANY_TRAINER_CATALOG")
	expectedCatalogSHA256 := os.Getenv("ASCENDANY_TRAINER_CATALOG_SHA256")
	if snapshotPath == "" || catalogPath == "" || expectedCatalogSHA256 == "" {
		t.Fatal("trainer snapshot, catalog, and catalog SHA-256 environment are required")
	}

	snapshotFile, err := os.Open(snapshotPath)
	if err != nil {
		t.Fatalf("open snapshot: %v", err)
	}
	validator, err := pintia.NewEmbeddedValidator(pintia.DefaultLimits())
	if err != nil {
		t.Fatalf("construct snapshot validator: %v", err)
	}
	snapshot, err := validator.ValidateReader(context.Background(), snapshotFile)
	closeErr := snapshotFile.Close()
	if err != nil {
		t.Fatalf("validate snapshot: %v", err)
	}
	if closeErr != nil {
		t.Fatalf("close snapshot: %v", closeErr)
	}

	catalogRaw, err := os.ReadFile(catalogPath)
	if err != nil {
		t.Fatalf("read catalog: %v", err)
	}
	catalog, canonical, digest, err := parseKnowledgeCatalog(json.RawMessage(catalogRaw))
	if err != nil {
		t.Fatalf("parse catalog: %v", err)
	}
	if string(canonical) != string(catalogRaw) || digest != expectedCatalogSHA256 {
		t.Fatalf("catalog canonical digest = %s, expected %s", digest, expectedCatalogSHA256)
	}
	if len(snapshot.Problems) != 15 || len(catalog.Assignments) != 15 {
		t.Fatalf("coverage requires 15 snapshot problems and assignments, got %d and %d", len(snapshot.Problems), len(catalog.Assignments))
	}

	assignmentByProblemID := make(map[string]problemAssignment, len(catalog.Assignments))
	for _, assignment := range catalog.Assignments {
		if assignment.Platform != "pintia" {
			t.Fatalf("assignment %q platform = %q", assignment.ProblemID, assignment.Platform)
		}
		assignmentByProblemID[assignment.ProblemID] = assignment
	}
	covered := make(map[string]struct{}, len(snapshot.Problems))
	for _, problem := range snapshot.Problems {
		var maxScore *string
		if problem.MaxScore != nil {
			value := problem.MaxScore.String()
			maxScore = &value
		}
		var timeLimitMS *int64
		if problem.TimeLimitMS != nil {
			value, conversionErr := problem.TimeLimitMS.Int64()
			if conversionErr != nil {
				t.Fatalf("problem %q time limit: %v", problem.ProblemID, conversionErr)
			}
			timeLimitMS = &value
		}
		var memoryLimitBytes *int64
		if problem.MemoryLimitBytes != nil {
			value, conversionErr := problem.MemoryLimitBytes.Int64()
			if conversionErr != nil {
				t.Fatalf("problem %q memory limit: %v", problem.ProblemID, conversionErr)
			}
			memoryLimitBytes = &value
		}
		fact, factErr := buildProblemFact(problemRow{
			SnapshotID: 1, ProblemSetID: snapshot.Exam.ProblemSetID,
			ProblemSetProblemID: problem.ProblemSetProblemID, SourceURL: snapshot.Exam.SourceURL,
			Platform: "pintia", ProblemID: problem.ProblemID, Title: problem.Title,
			ContentHTML: problem.ContentHTML, MaxScore: maxScore,
			TimeLimitMS: timeLimitMS, MemoryLimitBytes: memoryLimitBytes,
		})
		if factErr != nil {
			t.Fatalf("build problem fact %q: %v", problem.ProblemID, factErr)
		}
		assignment, exists := assignmentByProblemID[problem.ProblemID]
		if !exists {
			t.Fatalf("catalog lacks current problem %q", problem.ProblemID)
		}
		if assignment.ProblemFactSHA256 != fact.ProblemFactSHA256 {
			t.Fatalf("problem %q fact SHA-256 = %s, catalog = %s", problem.ProblemID, fact.ProblemFactSHA256, assignment.ProblemFactSHA256)
		}
		covered[problem.ProblemID] = struct{}{}
	}
	if len(covered) != len(assignmentByProblemID) {
		t.Fatalf("catalog contains assignments outside the current snapshot: covered=%d assignments=%d", len(covered), len(assignmentByProblemID))
	}
	t.Logf("exact current problem-fact coverage: %d assignments; catalog SHA-256: %s", len(covered), digest)
}

