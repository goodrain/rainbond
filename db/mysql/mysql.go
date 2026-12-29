// Copyright (C) 2014-2018 Goodrain Co., Ltd.
// RAINBOND, Application Management Platform

// This program is free software: you can redistribute it and/or modify
// it under the terms of the GNU General Public License as published by
// the Free Software Foundation, either version 3 of the License, or
// (at your option) any later version. For any non-GPL usage of Rainbond,
// one or multiple Commercial Licenses authorized by Goodrain Co., Ltd.
// must be obtained first.

// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
// GNU General Public License for more details.

// You should have received a copy of the GNU General Public License
// along with this program. If not, see <http://www.gnu.org/licenses/>.

package mysql

import (
	"database/sql"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"sync"
	"time"

	gormbulkups "github.com/atcdot/gorm-bulk-upsert"

	"github.com/goodrain/rainbond/db/config"
	"github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
	"github.com/jinzhu/gorm"

	//import sqlite
	_ "github.com/jinzhu/gorm/dialects/sqlite"
	"github.com/sirupsen/logrus"

	// import sql driver manually
	_ "github.com/go-sql-driver/mysql"
	// import postgres
	_ "github.com/jinzhu/gorm/dialects/postgres"
)

// Manager db manager
type Manager struct {
	db      *gorm.DB
	config  config.Config
	initOne sync.Once
	initErr error
	models  []model.Interface
}

type cnbSeedVersion = constants.CNBVersion

// CreateManager create manager
func CreateManager(config config.Config) (*Manager, error) {
	var db *gorm.DB
	if config.DBType == "mysql" {
		logrus.Info("mysql db driver create")
		var err error
		db, err = gorm.Open("mysql", config.MysqlConnectionInfo+"?charset=utf8mb4&parseTime=True&loc=Local")
		if err != nil {
			return nil, err
		}
		// 获取底层的 sql.DB 对象
		sqlDB := db.DB()
		if err != nil {
			logrus.Errorf("failed to get sql.DB from gorm.DB: %v", err)
			return nil, err
		}
		// 循环 Ping 操作，最多重试 5 次，每次间隔 10 秒
		for {
			if err := sqlDB.Ping(); err != nil {
				logrus.Errorf("failed to connect to database: %v", err)
				// wait 2 seconds before retry
				time.Sleep(2 * time.Second)
			} else {
				logrus.Info("database connection successful")
				break
			}
		}

		// 设置连接池参数
		maxOpenConns := 2500
		maxIdleConns := 500
		maxLifeTime := 5
		if os.Getenv("DB_MAX_OPEN_CONNS") != "" {
			openCon, err := strconv.Atoi(os.Getenv("DB_MAX_OPEN_CONNS"))
			if err == nil {
				maxOpenConns = openCon
			}
		}
		if os.Getenv("DB_MAX_IDLE_CONNS") != "" {
			idleCon, err := strconv.Atoi(os.Getenv("DB_MAX_IDLE_CONNS"))
			if err == nil {
				maxIdleConns = idleCon
			}
		}
		if os.Getenv("DB_CONN_MAX_LIFE_TIME") != "" {
			lifeTime, err := strconv.Atoi(os.Getenv("DB_CONN_MAX_LIFE_TIME"))
			if err == nil {
				maxLifeTime = lifeTime
			}
		}
		// 配置连接池参数
		sqlDB.SetMaxOpenConns(maxOpenConns)                                // 设置最大打开连接数
		sqlDB.SetMaxIdleConns(maxIdleConns)                                // 设置最大空闲连接数
		sqlDB.SetConnMaxLifetime(time.Duration(maxLifeTime) * time.Minute) //
	}
	if config.DBType == "cockroachdb" {
		var err error
		addr := config.MysqlConnectionInfo
		db, err = gorm.Open("postgres", addr)
		if err != nil {
			return nil, err
		}
	}
	var releaseSQLiteLock func()
	if config.DBType == "sqlite" {
		sqlitePath := os.Getenv("SQLITE_DB_PATH")
		if sqlitePath == "" {
			sqlitePath = "/db/region.sqlite3"
		}
		sqliteDir := filepath.Dir(sqlitePath)
		if _, err := os.Stat(sqliteDir); err != nil {
			if !os.IsExist(err) {
				if err := os.MkdirAll(sqliteDir, 0777); err != nil {
					return nil, err
				}
			}
		}
		var err error
		releaseSQLiteLock, err = acquireSQLiteInitLock(sqlitePath)
		if err != nil {
			return nil, fmt.Errorf("acquire sqlite init lock: %w", err)
		}
		defer func() {
			if releaseSQLiteLock != nil {
				releaseSQLiteLock()
			}
		}()
		db, err = gorm.Open("sqlite3", sqliteDSN(sqlitePath))
		if err != nil {
			return nil, err
		}
		if sqlDB := db.DB(); sqlDB != nil {
			// Do not pin MaxOpenConns to 1: WAL mode allows concurrent readers
			// alongside a writer, while _txlock=immediate + _busy_timeout
			// serialize write transactions without starving pool checkouts.
			sqlDB.SetMaxIdleConns(10)
		}
		db.Exec("PRAGMA busy_timeout = 30000")
		db.Exec("PRAGMA journal_mode = WAL")
		db.Exec("PRAGMA synchronous = NORMAL")
	}
	if config.ShowSQL {
		db = db.Debug()
	}
	logrus.Info("db init success")
	manager := &Manager{
		db:      db,
		config:  config,
		initOne: sync.Once{},
	}

	db.SetLogger(manager)
	logrus.Info("register table model")
	manager.RegisterTableModel()
	logrus.Info("check table")
	if err := manager.CheckTable(); err != nil {
		_ = manager.CloseManager()
		return nil, fmt.Errorf("required database migration failed: %w", err)
	}
	logrus.Debug("mysql db driver create")
	return manager, nil
}

func sqliteDSN(path string) string {
	return path + "?_busy_timeout=30000&_journal_mode=WAL&_synchronous=NORMAL&_txlock=immediate"
}

// CloseManager 关闭管理器
func (m *Manager) CloseManager() error {
	return m.db.Close()
}

// Begin begin a transaction
func (m *Manager) Begin() *gorm.DB {
	return m.db.Begin()
}

// DB returns the db.
func (m *Manager) DB() *gorm.DB {
	return m.db
}

// EnsureEndTransactionFunc -
func (m *Manager) EnsureEndTransactionFunc() func(tx *gorm.DB) {
	return func(tx *gorm.DB) {
		if r := recover(); r != nil {
			logrus.Errorf("Unexpected panic occurred, rollback transaction: %v", r)
			tx.Rollback()
		}
	}
}

// Print Print
func (m *Manager) Print(v ...interface{}) {
	logrus.Info(v...)
}

// RegisterTableModel register table model
func (m *Manager) RegisterTableModel() {
	m.models = append(m.models, &model.RecoveryObject{})
	m.models = append(m.models, &model.Tenants{})
	m.models = append(m.models, &model.TenantServices{})
	m.models = append(m.models, &model.TenantServicesPort{})
	m.models = append(m.models, &model.TenantServiceRelation{})
	m.models = append(m.models, &model.TenantServiceEnvVar{})
	m.models = append(m.models, &model.TenantServiceMountRelation{})
	m.models = append(m.models, &model.TenantServiceVolume{})
	m.models = append(m.models, &model.TenantServiceLable{})
	m.models = append(m.models, &model.TenantServiceProbe{})
	m.models = append(m.models, &model.LicenseInfo{})
	m.models = append(m.models, &model.TenantServicesDelete{})
	m.models = append(m.models, &model.TenantServiceLBMappingPort{})
	m.models = append(m.models, &model.TenantPlugin{})
	m.models = append(m.models, &model.TenantPluginBuildVersion{})
	m.models = append(m.models, &model.TenantServicePluginRelation{})
	m.models = append(m.models, &model.TenantPluginVersionEnv{})
	m.models = append(m.models, &model.TenantPluginVersionDiscoverConfig{})
	m.models = append(m.models, &model.CodeCheckResult{})
	m.models = append(m.models, &model.ServiceEvent{})
	m.models = append(m.models, &model.VersionInfo{})
	m.models = append(m.models, &model.CleanupStorage{}, &model.CleanupOperation{}, &model.CleanupParticipant{}, &model.CleanupReferenceWriter{})
	m.models = append(m.models, &model.TenantServicesStreamPluginPort{})
	m.models = append(m.models, &model.RegionProcotols{})
	m.models = append(m.models, &model.LocalScheduler{})
	m.models = append(m.models, &model.NotificationEvent{})
	m.models = append(m.models, &model.AppStatus{})
	m.models = append(m.models, &model.AppBackup{})
	m.models = append(m.models, &model.UploadSession{})
	m.models = append(m.models, &model.PackageUploadUse{})
	m.models = append(m.models, &model.ServiceSourceConfig{})
	m.models = append(m.models, &model.Application{})
	m.models = append(m.models, &model.ApplicationConfigGroup{})
	m.models = append(m.models, &model.ConfigGroupService{})
	m.models = append(m.models, &model.ConfigGroupItem{})
	// gateway
	m.models = append(m.models, &model.Certificate{})
	m.models = append(m.models, &model.RuleExtension{})
	m.models = append(m.models, &model.HTTPRule{})
	m.models = append(m.models, &model.HTTPRuleRewrite{})
	m.models = append(m.models, &model.TCPRule{})
	m.models = append(m.models, &model.TenantServiceConfigFile{})
	m.models = append(m.models, &model.Endpoint{})
	m.models = append(m.models, &model.ThirdPartySvcDiscoveryCfg{})
	m.models = append(m.models, &model.GwRuleConfig{})

	// volumeType
	m.models = append(m.models, &model.TenantServiceVolumeType{})
	// pod autoscaler
	m.models = append(m.models, &model.TenantServiceAutoscalerRules{})
	m.models = append(m.models, &model.TenantServiceAutoscalerRuleMetrics{})
	m.models = append(m.models, &model.TenantServiceScalingRecords{})
	m.models = append(m.models, &model.TenantServiceMonitor{})
	m.models = append(m.models, &model.ComponentK8sAttributes{})
	m.models = append(m.models, &model.K8sResource{})
	m.models = append(m.models, &model.KeyValue{})
	m.models = append(m.models, &model.EnterpriseLanguageVersion{})
	m.models = append(m.models, &model.EnterpriseOverScore{})
}

// CheckTable check and create tables
func (m *Manager) CheckTable() error {
	m.initOne.Do(func() {
		for _, md := range m.models {
			// Only the language catalog is a required 6.13 migration here.
			// Leave unrelated historical best-effort DDL unchanged.
			if _, required := md.(*model.EnterpriseLanguageVersion); required {
				database := m.db
				if m.config.DBType == "mysql" {
					database = database.Set("gorm:table_options", "ENGINE=InnoDB charset=utf8mb4")
				}
				if err := database.AutoMigrate(md).Error; err != nil {
					m.initErr = fmt.Errorf("migrate required table %s: %w", md.TableName(), err)
					return
				}
				continue
			}
			if !m.db.HasTable(md) {
				if m.config.DBType == "mysql" {
					err := m.db.Set("gorm:table_options", "ENGINE=InnoDB charset=utf8mb4").CreateTable(md).Error
					if err != nil {
						logrus.Errorf("auto create table %s to db error."+err.Error(), md.TableName())
					} else {
						logrus.Infof("auto create table %s to db success", md.TableName())
					}
				}
				if m.config.DBType == "cockroachdb" { //cockroachdb
					err := m.db.CreateTable(md).Error
					if err != nil {
						logrus.Errorf("auto create cockroachdb table %s to db error."+err.Error(), md.TableName())
					} else {
						logrus.Infof("auto create cockroachdb table %s to db success", md.TableName())
					}
				}
				if m.config.DBType == "sqlite" {
					err := m.db.CreateTable(md).Error
					if err != nil {
						logrus.Errorf("auto create sqlite table %s to db error."+err.Error(), md.TableName())
					} else {
						logrus.Infof("auto create sqlite table %s to db success", md.TableName())
					}
				}
			} else {
				if err := m.db.AutoMigrate(md).Error; err != nil {
					logrus.Errorf("auto Migrate table %s to db error."+err.Error(), md.TableName())
				}
			}
		}
		m.initErr = m.patchTable()
	})
	return m.initErr
}

func (m *Manager) patchTable() error {
	count := -1
	if err := backfillLegacyLongVersionStrategy(m.db); err != nil {
		return fmt.Errorf("backfill legacy language versions: %w", err)
	}
	if err := deduplicateLanguageVersions(m.db); err != nil {
		return fmt.Errorf("deduplicate enterprise_language_version rows: %w", err)
	}
	if err := m.patchLanguageVersionUniqueIndex(); err != nil {
		return fmt.Errorf("patch enterprise_language_version unique index: %w", err)
	}
	if err := m.db.Model(&model.EnterpriseLanguageVersion{}).Count(&count).Error; err != nil {
		return fmt.Errorf("count language versions: %w", err)
	}
	var err error
	if count == 0 {
		err = m.initLanguageVersion()
	} else {
		err = m.updateLanguageVersions()
	}
	if err != nil {
		return fmt.Errorf("initialize language versions: %w", err)
	}
	if m.config.DBType == "sqlite" {
		return nil
	}
	if err := m.db.Exec("alter table tenant_services_envs modify column attr_value text;").Error; err != nil {
		logrus.Errorf("alter table tenant_services_envs error %s", err.Error())
	}

	if err := m.db.Exec("alter table tenant_services_event modify column request_body varchar(1024);").Error; err != nil {
		logrus.Errorf("alter table tenant_services_envent error %s", err.Error())
	}

	if err := m.db.Exec("update gateway_tcp_rule set ip=? where ip=?", "0.0.0.0", "").Error; err != nil {
		logrus.Errorf("update gateway_tcp_rule data error %s", err.Error())
	}
	if err := m.db.Exec("alter table tenant_services_volume modify column volume_type varchar(64);").Error; err != nil {
		logrus.Errorf("alter table tenant_services_volume error: %s", err.Error())
	}
	if err := m.db.Exec("update tenants set namespace=uuid where namespace is NULL;").Error; err != nil {
		logrus.Errorf("update tenants namespace error: %s", err.Error())
	}
	if err := m.db.Exec("update applications set k8s_app=concat('app-',LEFT(app_id,8)) where k8s_app is NULL;").Error; err != nil {
		logrus.Errorf("update tenants namespace error: %s", err.Error())
	}
	if err := m.db.Exec("update tenant_services set k8s_component_name=service_alias where k8s_component_name is NULL;").Error; err != nil {
		logrus.Errorf("update tenants namespace error: %s", err.Error())
	}
	if err := m.db.Exec("alter  table tenant_services_probe modify column cmd longtext;").Error; err != nil {
		logrus.Errorf("alter table tenant_services_probe error: %s", err.Error())
	}
	if err := m.db.Exec("alter  table app_config_group_item modify column item_value longtext;").Error; err != nil {
		logrus.Errorf("alter table app_config_group_item error: %s", err.Error())
	}

	if err := m.db.Exec("alter table applications modify column governance_mode varchar(255) DEFAULT 'KUBERNETES_NATIVE_SERVICE';").Error; err != nil {
		logrus.Errorf("alter table applications error: %s", err.Error())
	}

	if err := m.db.Exec("alter table tenant_services_volume_type modify column storage_class_detail longtext;").Error; err != nil {
		logrus.Errorf("alter table applications error: %s", err.Error())
	}
	return nil
}

func (m *Manager) initLanguageVersion() error {
	versions := allSeedLanguageVersions()
	dbType := m.db.Dialect().GetName()
	if dbType == "sqlite3" {
		for _, version := range versions {
			if err := m.db.Create(version).Error; err != nil {
				return err
			}
		}
		return nil
	}
	var objects []interface{}
	for _, version := range versions {
		objects = append(objects, *version)
	}
	return gormbulkups.BulkUpsert(m.db, objects, 2000)
}

func (m *Manager) updateLanguageVersions() (err error) {
	versions := slugSeedLanguageVersions()
	// Kubernetes initializes after the database. Synchronize only once the
	// original imported/bootstrap source is available; preserve required errors.
	if cnbruntime.SnapshotSourceConfigured() {
		defer func() {
			if err == nil {
				if syncErr := SyncCurrentCNBLanguageVersions(m.db); syncErr != nil {
					err = fmt.Errorf("sync current cnb language versions: %w", syncErr)
				}
			}
		}()
	}

	dbType := m.db.Dialect().GetName()
	if dbType == "sqlite3" {
		for _, version := range versions {
			// Check if the version exists
			var existing model.EnterpriseLanguageVersion
			if err := m.db.Where("lang = ? AND version = ? AND build_strategy = ?", version.Lang, version.Version, version.BuildStrategy).First(&existing).Error; err != nil {
				if gorm.IsRecordNotFoundError(err) {
					// Version doesn't exist, create it
					if err := m.db.Create(version).Error; err != nil {
						return fmt.Errorf("create language version %s-%s: %w", version.Lang, version.Version, err)
					}
					logrus.Infof("added new language version: %s-%s", version.Lang, version.Version)
				} else {
					return err
				}
			} else {
				// Version exists, update if it's a system version
				if version.System {
					existing.FirstChoice = version.FirstChoice
					existing.FileName = version.FileName
					existing.Show = version.Show
					existing.System = version.System
					existing.BuildStrategy = version.BuildStrategy
					existing.IsAllowed = version.IsAllowed
					if err := m.db.Save(&existing).Error; err != nil {
						return fmt.Errorf("update language version %s-%s: %w", version.Lang, version.Version, err)
					}
				}
			}
		}
		return nil
	}

	// For MySQL/CockroachDB, use bulk upsert
	var objects []interface{}
	for _, version := range versions {
		// Only update system versions
		if version.System {
			objects = append(objects, *version)
		}
	}
	if len(objects) > 0 {
		if err := gormbulkups.BulkUpsert(m.db, objects, 2000); err != nil {
			return fmt.Errorf("update language versions in batch: %w", err)
		}
		logrus.Info("successfully updated language versions")
	}
	return nil
}

func (m *Manager) patchLanguageVersionUniqueIndex() error {
	switch m.config.DBType {
	case "mysql":
		var columns sql.NullString
		row := m.db.Raw("SELECT GROUP_CONCAT(column_name ORDER BY seq_in_index) FROM information_schema.statistics WHERE table_schema = DATABASE() AND table_name = ? AND index_name = ?", "enterprise_language_version", "lang_version_unique").Row()
		if err := row.Scan(&columns); err != nil {
			return err
		}
		if columns.Valid && columns.String == "lang,version,build_strategy" {
			return nil
		}
		if columns.Valid && columns.String != "" {
			if err := m.db.Exec("alter table enterprise_language_version drop index lang_version_unique;").Error; err != nil {
				return err
			}
		}
		return m.db.Exec("alter table enterprise_language_version add unique index lang_version_unique (lang, version, build_strategy);").Error
	case "sqlite":
		if err := m.db.Exec("DROP INDEX IF EXISTS lang_version_unique;").Error; err != nil {
			return err
		}
		return m.db.Exec("CREATE UNIQUE INDEX IF NOT EXISTS lang_version_unique ON enterprise_language_version(lang, version, build_strategy);").Error
	default:
		return nil
	}
}

func applySeedLongVersionDefaults(versions []*model.EnterpriseLanguageVersion) {
	for _, version := range versions {
		if version == nil {
			continue
		}
		version.BuildStrategy = model.LongVersionBuildStrategySlug
		version.IsAllowed = true
	}
}

func slugSeedLanguageVersions() []*model.EnterpriseLanguageVersion {
	var versions []*model.EnterpriseLanguageVersion
	versions = append(versions, GolangInitVersion...)
	versions = append(versions, NodeInitVersion...)
	versions = append(versions, WebCompilerInitVersion...)
	versions = append(versions, OpenJDKInitVersion...)
	versions = append(versions, MavenInitVersion...)
	versions = append(versions, PythonInitVersion...)
	versions = append(versions, NetRuntimeInitVersion...)
	versions = append(versions, NetCompilerInitVersion...)
	versions = append(versions, PHPInitVersion...)
	versions = append(versions, WebRuntimeInitVersion...)
	// Keep ORM-assigned identities local to each database initialization.
	for i, version := range versions {
		copy := *version
		versions[i] = &copy
	}
	applySeedLongVersionDefaults(versions)
	return versions
}

func cnbSeedLanguageVersions() []*model.EnterpriseLanguageVersion {
	var versions []*model.EnterpriseLanguageVersion
	for _, language := range []struct{ key, name string }{
		{"java", "openJDK"}, {"nodejs", "node"}, {"python", "python"},
		{"golang", "golang"}, {"dotnet", "dotnet"}, {"php", "php"},
	} {
		versions = append(versions, buildStrategySeedVersions(language.name,
			model.LongVersionBuildStrategyCNB, constants.CNBVersions(language.key))...)
	}
	return versions
}

func allSeedLanguageVersions() []*model.EnterpriseLanguageVersion {
	versions := slugSeedLanguageVersions()
	versions = append(versions, cnbSeedLanguageVersions()...)
	return versions
}

func buildStrategySeedVersions(lang, buildStrategy string, versions []cnbSeedVersion) []*model.EnterpriseLanguageVersion {
	var records []*model.EnterpriseLanguageVersion
	for _, version := range versions {
		records = append(records, &model.EnterpriseLanguageVersion{
			Lang:          lang,
			Version:       version.Version,
			BuildStrategy: buildStrategy,
			FirstChoice:   version.Default,
			System:        true,
			Show:          true,
			IsAllowed:     true,
		})
	}
	return records
}

func deduplicateLanguageVersions(db *gorm.DB) error {
	var versions []model.EnterpriseLanguageVersion
	query := db
	for _, clause := range longVersionDeduplicationOrderClauses(db) {
		query = query.Order(clause)
	}
	if err := query.Find(&versions).Error; err != nil {
		return err
	}
	if len(versions) < 2 {
		return nil
	}

	type keeperState struct {
		version *model.EnterpriseLanguageVersion
		dirty   bool
	}

	keepers := make(map[string]*keeperState, len(versions))
	var deleteIDs []uint
	for i := range versions {
		version := versions[i]
		version.BuildStrategy = normalizeSeedLongVersionBuildStrategy(version.BuildStrategy)
		key := buildSeedLongVersionDedupKey(version.Lang, version.Version, version.BuildStrategy)

		if existing, ok := keepers[key]; ok {
			if mergeStoredLanguageVersion(existing.version, &version) {
				existing.dirty = true
			}
			deleteIDs = append(deleteIDs, version.ID)
			continue
		}

		keep := version
		keepers[key] = &keeperState{version: &keep}
	}

	if len(deleteIDs) == 0 {
		return nil
	}

	tx := db.Begin()
	if tx.Error != nil {
		return tx.Error
	}
	for _, keeper := range keepers {
		if !keeper.dirty {
			continue
		}
		if err := tx.Save(keeper.version).Error; err != nil {
			tx.Rollback()
			return err
		}
	}
	if err := tx.Where("ID IN (?)", deleteIDs).Delete(&model.EnterpriseLanguageVersion{}).Error; err != nil {
		tx.Rollback()
		return err
	}
	return tx.Commit().Error
}

// syncCNBLanguageVersions updates inventory without replacing administrator policy.
// Use the same read/create path for SQLite and MySQL; a bulk upsert of seed
// booleans would re-enable administrator-disabled runtimes at every restart.
func syncCNBLanguageVersions(db *gorm.DB, versions []*model.EnterpriseLanguageVersion) error {
	active := map[string]bool{}
	for _, version := range versions {
		active[buildSeedLongVersionDedupKey(version.Lang, version.Version, version.BuildStrategy)] = true
	}
	var stored []model.EnterpriseLanguageVersion
	if err := db.Where("build_strategy = ?", model.LongVersionBuildStrategyCNB).Find(&stored).Error; err != nil {
		return err
	}
	hasDefault := map[string]bool{}
	for _, row := range stored {
		if row.FirstChoice && row.Show && row.IsAllowed && active[buildSeedLongVersionDedupKey(row.Lang, row.Version, row.BuildStrategy)] {
			hasDefault[row.Lang] = true
		}
	}

	for _, version := range versions {
		var existing model.EnterpriseLanguageVersion
		err := db.Where("lang = ? AND version = ? AND build_strategy = ?", version.Lang, version.Version, version.BuildStrategy).First(&existing).Error
		if gorm.IsRecordNotFoundError(err) {
			candidate := *version
			candidate.FirstChoice = version.FirstChoice && candidate.Show && candidate.IsAllowed && !hasDefault[version.Lang]
			if createErr := db.Create(&candidate).Error; createErr != nil {
				if !isCNBCatalogUniqueConflict(createErr) {
					return createErr
				}
				// Another API instance may have inserted the exact composite key after
				// our First. Re-read its row; never overwrite its administrator policy.
				if reloadErr := db.Where("lang = ? AND version = ? AND build_strategy = ?", version.Lang, version.Version, version.BuildStrategy).First(&existing).Error; reloadErr != nil {
					return fmt.Errorf("create CNB version %s-%s: %w; reload after duplicate insert: %w", version.Lang, version.Version, createErr, reloadErr)
				}
			} else {
				if candidate.FirstChoice {
					hasDefault[version.Lang] = true
				}
				continue
			}
		} else if err != nil {
			return err
		}
		// Include a default created by the competing instance in this pass so a
		// later seed cannot introduce another default from the stale initial scan.
		if existing.FirstChoice && existing.Show && existing.IsAllowed {
			hasDefault[version.Lang] = true
		}
		updates := map[string]interface{}{"file_name": version.FileName}
		if existing.FirstChoice && (!existing.IsAllowed || !existing.Show) {
			updates["first_choice"] = false
		}
		// Recover a missing/invalid default only from this catalog's declared
		// preference, and only when the administrator permits and shows it.
		if version.FirstChoice && !hasDefault[version.Lang] && existing.IsAllowed && existing.Show {
			updates["first_choice"] = true
			hasDefault[version.Lang] = true
		}
		if err := db.Model(&existing).Updates(updates).Error; err != nil {
			return err
		}
	}
	return retireMissingSystemCNBVersions(db, versions)
}

func retireMissingSystemCNBVersions(db *gorm.DB, seedVersions []*model.EnterpriseLanguageVersion) error {
	activeVersions := make(map[string]struct{}, len(seedVersions))
	for _, version := range seedVersions {
		if version == nil {
			continue
		}
		activeVersions[buildSeedLongVersionDedupKey(version.Lang, version.Version, model.LongVersionBuildStrategyCNB)] = struct{}{}
	}

	var stored []model.EnterpriseLanguageVersion
	scope := db.NewScope(&model.EnterpriseLanguageVersion{})
	if err := db.Where("build_strategy = ? AND "+scope.Quote("system")+" = ?", model.LongVersionBuildStrategyCNB, true).Find(&stored).Error; err != nil {
		return err
	}

	for i := range stored {
		version := stored[i]
		key := buildSeedLongVersionDedupKey(version.Lang, version.Version, model.LongVersionBuildStrategyCNB)
		if _, ok := activeVersions[key]; ok && version.Show && version.IsAllowed {
			continue
		}
		if !version.FirstChoice {
			continue
		}
		// Availability is computed from the current inventory by the API. Do not
		// turn automatic retirement into an irreversible administrator denial, or
		// save a stale copy of administrator flags over a concurrent policy edit.
		if err := db.Model(&version).UpdateColumn("first_choice", false).Error; err != nil {
			return err
		}
	}
	return nil
}

func normalizeSeedLongVersionBuildStrategy(buildStrategy string) string {
	if buildStrategy == "" {
		return model.LongVersionBuildStrategySlug
	}
	return buildStrategy
}

func longVersionDeduplicationOrderClauses(db *gorm.DB) []string {
	scope := db.NewScope(&model.EnterpriseLanguageVersion{})
	return []string{
		scope.Quote("lang") + " ASC",
		scope.Quote("version") + " ASC",
		scope.Quote("build_strategy") + " ASC",
		scope.Quote("first_choice") + " DESC",
		scope.Quote("is_show") + " DESC",
		scope.Quote("is_allowed") + " DESC",
		scope.Quote("system") + " DESC",
		scope.Quote("ID") + " ASC",
	}
}

func buildSeedLongVersionDedupKey(lang, version, buildStrategy string) string {
	return lang + "\x00" + version + "\x00" + normalizeSeedLongVersionBuildStrategy(buildStrategy)
}

func mergeStoredLanguageVersion(target, source *model.EnterpriseLanguageVersion) bool {
	changed := false

	if normalized := normalizeSeedLongVersionBuildStrategy(target.BuildStrategy); target.BuildStrategy != normalized {
		target.BuildStrategy = normalized
		changed = true
	}
	if source.FirstChoice && !target.FirstChoice {
		target.FirstChoice = true
		changed = true
	}
	if source.Show && !target.Show {
		target.Show = true
		changed = true
	}
	if source.System && !target.System {
		target.System = true
		changed = true
	}
	if source.IsAllowed && !target.IsAllowed {
		target.IsAllowed = true
		changed = true
	}
	if target.EventID == "" && source.EventID != "" {
		target.EventID = source.EventID
		changed = true
	}
	if target.FileName == "" && source.FileName != "" {
		target.FileName = source.FileName
		changed = true
	}
	return changed
}

func backfillLegacyLongVersionStrategy(db *gorm.DB) error {
	return db.Model(&model.EnterpriseLanguageVersion{}).
		Where("build_strategy IS NULL OR build_strategy = ''").
		Updates(map[string]interface{}{
			"build_strategy": model.LongVersionBuildStrategySlug,
			"is_allowed":     true,
		}).Error
}

// GolangInitVersion -
var GolangInitVersion = []*model.EnterpriseLanguageVersion{
	{
		Lang:        "golang",
		Version:     "go1.25.1",
		FirstChoice: false,
		System:      true,
		FileName:    "go1.25.1.tar.gz",
		Show:        true,
	}, {
		Lang:        "golang",
		Version:     "go1.24.7",
		FirstChoice: false,
		System:      true,
		FileName:    "go1.24.7.tar.gz",
		Show:        true,
	}, {
		Lang:        "golang",
		Version:     "go1.23.12",
		FirstChoice: false,
		System:      true,
		FileName:    "go1.23.12.tar.gz",
		Show:        true,
	}, {
		Lang:        "golang",
		Version:     "go1.22.12",
		FirstChoice: false,
		System:      true,
		FileName:    "go1.22.12.tar.gz",
		Show:        true,
	}, {
		Lang:        "golang",
		Version:     "go1.21.13",
		FirstChoice: false,
		System:      true,
		FileName:    "go1.21.13.tar.gz",
		Show:        true,
	}, {
		Lang:        "golang",
		Version:     "go1.20.4",
		FirstChoice: true,
		System:      true,
		FileName:    "go1.20.4.tar.gz",
		Show:        true,
	}, {
		Lang:        "golang",
		Version:     "go1.19.9",
		FirstChoice: false,
		System:      true,
		FileName:    "go1.19.9.tar.gz",
		Show:        true,
	}, {
		Lang:        "golang",
		Version:     "go1.18.10",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "go1.18.10.tar.gz",
	}, {
		Lang:        "golang",
		Version:     "go1.17.13",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "go1.17.13.tar.gz",
	}, {
		Lang:        "golang",
		Version:     "go1.16.15",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "go1.16.15.tar.gz",
	}, {
		Lang:        "golang",
		Version:     "go1.15.15",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "go1.15.15.tar.gz",
	}, {
		Lang:        "golang",
		Version:     "go1.14.15",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "go1.14.15.tar.gz",
	}, {
		Lang:        "golang",
		Version:     "go1.13.15",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "go1.13.15.tar.gz",
	}, {
		Lang:        "golang",
		Version:     "go1.12.17",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "go1.12.17.tar.gz",
	},
}

// OpenJDKInitVersion -
var OpenJDKInitVersion = []*model.EnterpriseLanguageVersion{
	{
		Lang:        "openJDK",
		Version:     "25",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "OpenJDK25.tar.gz",
	}, {
		Lang:        "openJDK",
		Version:     "21",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "OpenJDK21.tar.gz",
	}, {
		Lang:        "openJDK",
		Version:     "17",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "OpenJDK17.tar.gz",
	}, {
		Lang:        "openJDK",
		Version:     "16",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "OpenJDK16.tar.gz",
	}, {
		Lang:        "openJDK",
		Version:     "15",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "OpenJDK15.tar.gz",
	}, {
		Lang:        "openJDK",
		Version:     "14",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "OpenJDK14.tar.gz",
	}, {
		Lang:        "openJDK",
		Version:     "13",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "OpenJDK13.tar.gz",
	}, {
		Lang:        "openJDK",
		Version:     "12",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "OpenJDK12.tar.gz",
	}, {
		Lang:        "openJDK",
		Version:     "11",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "OpenJDK11.tar.gz",
	}, {
		Lang:        "openJDK",
		Version:     "10",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "OpenJDK10.tar.gz",
	}, {
		Lang:        "openJDK",
		Version:     "1.9",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "OpenJDK1.9.tar.gz",
	},
	{
		Lang:        "openJDK",
		Version:     "1.8",
		FirstChoice: true,
		Show:        true,
		System:      true,
		FileName:    "OpenJDK1.8.tar.gz",
	},
}

// PythonInitVersion -
var PythonInitVersion = []*model.EnterpriseLanguageVersion{
	{
		Lang:        "python",
		Version:     "python-3.9.16",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Python3.9.16.tar.gz",
	}, {
		Lang:        "python",
		Version:     "python-3.8.16",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Python3.8.16.tar.gz",
	}, {
		Lang:        "python",
		Version:     "python-3.7.16",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Python3.7.16.tar.gz",
	}, {
		Lang:        "python",
		Version:     "python-3.6.15",
		FirstChoice: true,
		Show:        true,
		System:      true,
		FileName:    "Python3.6.15.tar.gz",
	}, {
		Lang:        "python",
		Version:     "python-3.5.6",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Python3.5.6.tar.gz",
	}, {
		Lang:        "python",
		Version:     "python-2.7.18",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Python2.7.18.tar.gz",
	},
}

// MavenInitVersion -
var MavenInitVersion = []*model.EnterpriseLanguageVersion{
	{
		Lang:        "maven",
		Version:     "3.9.1",
		FirstChoice: true,
		Show:        true,
		System:      true,
		FileName:    "Maven3.9.1.tar.gz",
	}, {
		Lang:        "maven",
		Version:     "3.8.8",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Maven3.8.8.tar.gz",
	}, {
		Lang:        "maven",
		Version:     "3.6.3",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Maven3.6.3.tar.gz",
	}, {
		Lang:        "maven",
		Version:     "3.5.4",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Maven3.5.4.tar.gz",
	}, {
		Lang:        "maven",
		Version:     "3.3.9",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Maven3.3.9.tar.gz",
	}, {
		Lang:        "maven",
		Version:     "3.2.5",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Maven3.2.5.tar.gz",
	}, {
		Lang:        "maven",
		Version:     "3.1.1",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Maven3.1.1.tar.gz",
	},
}

// PHPInitVersion -
var PHPInitVersion = []*model.EnterpriseLanguageVersion{
	{
		Lang:        "php",
		Version:     "8.2.5",
		FirstChoice: true,
		Show:        true,
		System:      true,
		FileName:    "php8.2.5.tar.gz",
	}, {
		Lang:        "php",
		Version:     "8.1.18",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "php8.1.18.tar.gz",
	},
}

// NodeInitVersion -
var NodeInitVersion = []*model.EnterpriseLanguageVersion{
	{
		Lang:        "node",
		Version:     "24.8.0",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Node24.8.0.tar.gz",
	}, {
		Lang:        "node",
		Version:     "23.11.1",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Node23.11.1.tar.gz",
	}, {
		Lang:        "node",
		Version:     "22.19.0",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Node22.19.0.tar.gz",
	}, {
		Lang:        "node",
		Version:     "21.7.3",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Node21.7.3.tar.gz",
	}, {
		Lang:        "node",
		Version:     "20.19.5",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Node20.19.5.tar.gz",
	}, {
		Lang:        "node",
		Version:     "20.0.0",
		FirstChoice: true,
		Show:        true,
		System:      true,
		FileName:    "Node20.0.0.tar.gz",
	}, {
		Lang:        "node",
		Version:     "19.9.0",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Node19.9.0.tar.gz",
	}, {
		Lang:        "node",
		Version:     "18.16.0",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Node18.16.0.tar.gz",
	}, {
		Lang:        "node",
		Version:     "17.9.1",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Node17.9.1.tar.gz",
	}, {
		Lang:        "node",
		Version:     "16.20.0",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Node16.20.0.tar.gz",
	}, {
		Lang:        "node",
		Version:     "16.15.0",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Node16.15.0.tar.gz",
	}, {
		Lang:        "node",
		Version:     "15.14.0",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Node15.14.0.tar.gz",
	}, {
		Lang:        "node",
		Version:     "14.21.3",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Node14.21.3.tar.gz",
	}, {
		Lang:        "node",
		Version:     "13.14.0",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Node13.14.0.tar.gz",
	}, {
		Lang:        "node",
		Version:     "12.22.12",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Node12.22.12.tar.gz",
	}, {
		Lang:        "node",
		Version:     "11.15.0",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "Node11.15.0.tar.gz",
	},
}

// WebCompilerInitVersion -
var WebCompilerInitVersion = []*model.EnterpriseLanguageVersion{
	{
		Lang:        "java_server",
		Version:     "tomcat85",
		FirstChoice: true,
		Show:        true,
		System:      true,
		FileName:    "tomcat85.tar.gz",
	}, {
		Lang:        "java_server",
		Version:     "tomcat7",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "tomcat7.tar.gz",
	}, {
		Lang:        "java_server",
		Version:     "tomcat8",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "tomcat8.tar.gz",
	}, {
		Lang:        "java_server",
		Version:     "tomcat9",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "tomcat9.tar.gz",
	}, {
		Lang:        "java_server",
		Version:     "jetty7",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "jetty7.tar.gz",
	}, {
		Lang:        "java_server",
		Version:     "jetty9",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "jetty9.tar.gz",
	},
}

// WebRuntimeInitVersion -
var WebRuntimeInitVersion = []*model.EnterpriseLanguageVersion{
	{
		Lang:        "web_runtime",
		Version:     "nginx",
		FirstChoice: true,
		Show:        true,
		System:      true,
		FileName:    "nginx-1.22.1-ubuntu-22.04.2.tar.gz",
	}, {
		Lang:        "web_runtime",
		Version:     "apache",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "apache-2.2.19.tar.gz",
	},
}

// NetCompilerInitVersion -
var NetCompilerInitVersion = []*model.EnterpriseLanguageVersion{
	{
		Lang:        "net_sdk",
		Version:     "2.2",
		FirstChoice: true,
		Show:        true,
		System:      true,
		FileName:    "mcr.microsoft.com/dotnet/core/sdk:2.2",
	}, {
		Lang:        "net_sdk",
		Version:     "2.1",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "mcr.microsoft.com/dotnet/core/sdk:2.1",
	},
}

// NetRuntimeInitVersion -
var NetRuntimeInitVersion = []*model.EnterpriseLanguageVersion{
	{
		Lang:        "net_runtime",
		Version:     "2.2",
		FirstChoice: true,
		Show:        true,
		System:      true,
		FileName:    "mcr.microsoft.com/dotnet/core/aspnet:2.2",
	}, {
		Lang:        "net_runtime",
		Version:     "2.1",
		FirstChoice: false,
		Show:        true,
		System:      true,
		FileName:    "mcr.microsoft.com/dotnet/core/aspnet:2.1",
	},
}

// SyncCNBSnapshot adds imported inventory without replacing administrator policy.
func SyncCNBSnapshot(database *gorm.DB, snapshot *cnbruntime.Snapshot) error {
	if err := snapshot.Validate(); err != nil {
		return err
	}
	var versions []*model.EnterpriseLanguageVersion
	names := map[string]string{"java": "openJDK", "nodejs": "node", "python": "python", "golang": "golang", "dotnet": "dotnet", "php": "php"}
	for key, entries := range snapshot.Languages {
		versions = append(versions, buildStrategySeedVersions(names[key], model.LongVersionBuildStrategyCNB, entries)...)
	}
	return syncCNBLanguageVersions(database, versions)
}

// SyncCurrentCNBLanguageVersions runs only after the Kubernetes source is ready.
// A fresh cluster keeps the generated bootstrap catalog; imported environments
// recover their own catalog and administrator defaults on every process start.
func SyncCurrentCNBLanguageVersions(database *gorm.DB) error {
	if cnbruntime.MemoryEnabled() {
		selection, err := cnbruntime.CurrentSelection()
		if err != nil {
			return err
		}
		return SyncCNBSelection(database, selection)
	}
	if !cnbruntime.SnapshotSourceConfigured() {
		return fmt.Errorf("CNB environment source is not initialized")
	}
	snapshot, err := cnbruntime.CurrentSnapshot()
	if err != nil {
		return err
	}
	if snapshot != nil {
		return SyncCNBSnapshot(database, snapshot)
	}
	return syncCNBLanguageVersions(database, cnbSeedLanguageVersions())
}

// SyncCNBSelection preserves administrator policy while refreshing actual inventory.
func SyncCNBSelection(database *gorm.DB, selected *cnbruntime.Selection) error {
	var stored []model.EnterpriseLanguageVersion
	if err := database.Where("build_strategy = ?", model.LongVersionBuildStrategyCNB).Find(&stored).Error; err != nil {
		return err
	}
	hasRows, hasPreference, hasAllowed := map[string]bool{}, map[string]bool{}, map[string]bool{}
	for _, row := range stored {
		hasRows[row.Lang] = true
		// Include retired versions: a retired preference permits migration to
		// the new declared default, while no preference records an admin clear.
		if row.FirstChoice {
			hasPreference[row.Lang] = true
		}
		if row.IsAllowed {
			hasAllowed[row.Lang] = true
		}
	}
	var versions []*model.EnterpriseLanguageVersion
	names := map[string]string{"java": "openJDK", "nodejs": "node", "python": "python", "golang": "golang", "dotnet": "dotnet", "php": "php"}
	for key, language := range selected.Catalog() {
		lang := names[key]
		seeds := buildStrategySeedVersions(lang, model.LongVersionBuildStrategyCNB, language.Versions)
		if hasRows[lang] && !hasAllowed[lang] {
			// When the administrator explicitly disallowed every stored version of a
			// language, keep newly discovered versions disabled rather than silently
			// reopening the language during an upgrade.
			for _, seed := range seeds {
				seed.Show = false
				seed.IsAllowed = false
				seed.FirstChoice = false
			}
		} else if hasRows[lang] && !hasPreference[lang] {
			for _, seed := range seeds {
				seed.FirstChoice = false
			}
		}
		versions = append(versions, seeds...)
	}
	return syncCNBLanguageVersions(database, versions)
}
