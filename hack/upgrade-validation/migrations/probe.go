// Database-only synthetic acceptance probe. Build this file inside each source
// module so CreateManager is the real baseline/candidate implementation.
package main

import (
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"os"
	"regexp"
	"strconv"

	"github.com/goodrain/rainbond/db/config"
	"github.com/goodrain/rainbond/db/model"
	coremysql "github.com/goodrain/rainbond/db/mysql"
	"github.com/jinzhu/gorm"
	"github.com/sirupsen/logrus"
)

type evidence struct {
	DatabaseOnly           bool   `json:"database_only"`
	PlatformDeployed       bool   `json:"platform_deployed"`
	Database               string `json:"database"`
	SourceSHA              string `json:"source_sha"`
	Phase                  string `json:"phase"`
	StartupSucceeded       bool   `json:"startup_succeeded"`
	CollectionSucceeded    bool   `json:"collection_succeeded"`
	RequiredSchemaComplete bool   `json:"required_schema_complete"`
	BuildStrategyPresent   bool   `json:"build_strategy_present"`
	UniqueIndexColumns     string `json:"unique_index_columns"`
	UniqueIndexUnique      bool   `json:"unique_index_unique"`
	RowCount               int    `json:"row_count"`
	DuplicateGroups        int    `json:"duplicate_groups"`
	CustomPolicyPreserved  bool   `json:"custom_policy_preserved"`
	PolicySHA256           string `json:"policy_sha256"`
}

type silentLogger struct{}

func (silentLogger) Print(...interface{}) {}

func main() {
	// Product startup may log SQL, DSNs or errors. The only output is our schema.
	logrus.SetOutput(io.Discard)
	log.SetOutput(io.Discard)
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, "isolated database probe failed; raw diagnostics withheld")
		os.Exit(1)
	}
}

func run() error {
	port, err := strconv.Atoi(os.Getenv("ACCEPTANCE_DB_PORT"))
	phase, source := os.Getenv("ACCEPTANCE_PHASE"), os.Getenv("ACCEPTANCE_SOURCE_SHA")
	allowed := map[string]bool{"seed": true, "candidate-first": true, "candidate-second": true, "candidate-denied-index": true, "candidate-recovered": true}
	if err != nil || port < 1 || port > 65535 || os.Getenv("ACCEPTANCE_ISOLATED_DB") != "true" ||
		!allowed[phase] || !regexp.MustCompile(`^[a-f0-9]{40}$`).MatchString(source) {
		return fmt.Errorf("dedicated run identity required")
	}
	file := os.Getenv("ACCEPTANCE_DB_CREDENTIAL_FILE")
	info, err := os.Stat(file)
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm() != 0600 || info.Size() != 64 {
		return fmt.Errorf("temporary credential file required")
	}
	password, err := os.ReadFile(file)
	if err != nil || !regexp.MustCompile(`^[a-f0-9]{64}$`).Match(password) {
		return fmt.Errorf("temporary credential invalid")
	}
	username := "root"
	if os.Getenv("ACCEPTANCE_LIMITED_DB") == "true" {
		username = "acceptance_limited"
	}
	dsn := username + ":" + string(password) + "@tcp(127.0.0.1:" + strconv.Itoa(port) + ")/acceptance_region"
	result := evidence{DatabaseOnly: true, Database: "mysql", SourceSHA: source, Phase: phase}
	manager, startupErr := coremysql.CreateManager(config.Config{DBType: "mysql", MysqlConnectionInfo: dsn})
	result.StartupSucceeded = startupErr == nil && manager != nil
	var database *gorm.DB
	if result.StartupSucceeded {
		database = manager.DB()
		defer manager.CloseManager()
		if phase == "seed" {
			row := model.EnterpriseLanguageVersion{Lang: "java", Version: "acceptance-preserved-custom", BuildStrategy: "cnb", FirstChoice: false, System: false, Show: false, IsAllowed: false}
			if err := database.Create(&row).Error; err != nil {
				return err
			}
		}
	} else {
		// Never call CreateManager again after rejection. Open only for SELECTs;
		// the collector below cannot repair schema or insert any language seed.
		database, err = gorm.Open("mysql", dsn+"?charset=utf8mb4&parseTime=True&loc=Local")
		if err != nil {
			return err
		}
		defer database.Close()
	}
	database.SetLogger(silentLogger{})
	database.LogMode(false)
	result.CollectionSucceeded = collect(database, &result) == nil
	return json.NewEncoder(os.Stdout).Encode(result)
}

func collect(database *gorm.DB, result *evidence) error {
	var strategy int
	if err := database.Raw("SELECT COUNT(*) FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name='enterprise_language_version' AND column_name='build_strategy'").Row().Scan(&strategy); err != nil {
		return err
	}
	result.BuildStrategyPresent = strategy == 1
	var columns sql.NullString
	var nonUnique sql.NullInt64
	if err := database.Raw("SELECT GROUP_CONCAT(column_name ORDER BY seq_in_index),MAX(non_unique) FROM information_schema.statistics WHERE table_schema=DATABASE() AND table_name='enterprise_language_version' AND index_name='lang_version_unique'").Row().Scan(&columns, &nonUnique); err != nil {
		return err
	}
	result.UniqueIndexColumns = columns.String
	result.UniqueIndexUnique = nonUnique.Valid && nonUnique.Int64 == 0
	result.RequiredSchemaComplete = result.BuildStrategyPresent && result.UniqueIndexUnique && columns.Valid && columns.String == "lang,version,build_strategy"
	if err := database.Raw("SELECT COUNT(*) FROM (SELECT lang,version,build_strategy FROM enterprise_language_version GROUP BY lang,version,build_strategy HAVING COUNT(*)>1) duplicate_groups").Row().Scan(&result.DuplicateGroups); err != nil {
		return err
	}
	var rows []model.EnterpriseLanguageVersion
	if err := database.Order("ID").Find(&rows).Error; err != nil {
		return err
	}
	result.RowCount = len(rows)
	policies := make([]map[string]interface{}, 0, len(rows))
	customCount := 0
	for _, row := range rows {
		policies = append(policies, map[string]interface{}{"id": row.ID, "lang": row.Lang, "version": row.Version, "strategy": row.BuildStrategy,
			"allowed": row.IsAllowed, "show": row.Show, "system": row.System, "first_choice": row.FirstChoice})
		if row.Version == "acceptance-preserved-custom" {
			customCount++
			result.CustomPolicyPreserved = row.Lang == "java" && row.BuildStrategy == "cnb" && !row.System && !row.IsAllowed && !row.Show && !row.FirstChoice
		}
	}
	result.CustomPolicyPreserved = result.CustomPolicyPreserved && customCount == 1
	body, err := json.Marshal(policies)
	if err != nil {
		return err
	}
	digest := sha256.Sum256(body)
	result.PolicySHA256 = hex.EncodeToString(digest[:])
	return nil
}
