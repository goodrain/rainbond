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

package dao

import (
	"time"
	"unicode/utf8"

	"github.com/goodrain/rainbond/db/errors"
	"github.com/goodrain/rainbond/db/model"
	cleanupguard "github.com/goodrain/rainbond/pkg/cleanup"
	"github.com/jinzhu/gorm"
	pkgerr "github.com/pkg/errors"
)

// DeleteVersionByEventID DeleteVersionByEventID
func (c *VersionInfoDaoImpl) DeleteVersionByEventID(eventID string) error {
	version := &model.VersionInfo{
		EventID: eventID,
	}
	if err := c.DB.Where("event_id = ? ", eventID).Delete(version).Error; err != nil {
		return err
	}
	return nil
}

// DeleteVersionByServiceID DeleteVersionByServiceID
func (c *VersionInfoDaoImpl) DeleteVersionByServiceID(serviceID string) error {
	var version model.VersionInfo
	if err := c.DB.Where("service_id = ? ", serviceID).Delete(&version).Error; err != nil {
		return err
	}
	return nil
}

// AddModel AddModel
func (c *VersionInfoDaoImpl) AddModel(mo model.Interface) error {
	result := mo.(*model.VersionInfo)
	// Imported/new rows have no trusted content result. Native VM builds set it
	// together with their successful artifact through the existing update path.
	result.VMSourceMedia = ""
	result.CommitMsg = truncateVersionCommitMsg(result.CommitMsg)
	return cleanupguard.WithReferenceMutation(c.DB, versionReferenceScopes(result), func(tx *gorm.DB) error {
		var oldResult model.VersionInfo
		err := tx.Where("build_version=? and service_id=?", result.BuildVersion, result.ServiceID).First(&oldResult).Error
		if err == nil {
			return errors.ErrRecordAlreadyExist
		}
		if !gorm.IsRecordNotFoundError(err) {
			return err
		}
		revision, err := cleanupguard.NewActivationRevision()
		if err != nil {
			return err
		}
		result.ActivationRevision = revision
		if err := tx.Create(result).Error; err != nil {
			return err
		}
		if result.FinalStatus == "success" {
			return cleanupguard.TransferImportedReferencesToVersions(tx)
		}
		return nil
	})
}

// UpdateModel UpdateModel
func (c *VersionInfoDaoImpl) UpdateModel(mo model.Interface) error {
	result := mo.(*model.VersionInfo)
	result.CommitMsg = truncateVersionCommitMsg(result.CommitMsg)
	if result.ID == 0 || result.ServiceID == "" || result.BuildVersion == "" {
		return gorm.ErrRecordNotFound
	}
	return cleanupguard.WithReferenceMutation(c.DB, versionReferenceScopes(result), func(tx *gorm.DB) error {
		// Save performs FirstOrCreate when an UPDATE affects no rows. A late build
		// callback must never resurrect a retired version or overwrite a newer
		// activation checkpoint copied into an earlier in-memory VersionInfo.
		changes := map[string]interface{}{}
		for _, field := range tx.NewScope(result).Fields() {
			if !field.IsNormal || field.IsPrimaryKey {
				continue
			}
			switch field.DBName {
			case "activation_revision", "create_time", "event_id", "service_id", "build_version":
				continue
			}
			changes[field.DBName] = field.Field.Interface()
		}
		condition := "ID = ? AND service_id = ? AND build_version = ? AND event_id = ?"
		args := []interface{}{result.ID, result.ServiceID, result.BuildVersion, result.EventID}
		updated := tx.Model(&model.VersionInfo{}).Where(condition, args...).Updates(changes)
		if updated.Error != nil {
			return updated.Error
		}
		if updated.RowsAffected == 0 {
			// MySQL can report zero for an unchanged row; distinguish that from a
			// record deleted concurrently, without inserting it again.
			var count int
			if err := tx.Model(&model.VersionInfo{}).Where(condition, args...).Count(&count).Error; err != nil {
				return err
			}
			if count == 0 {
				return gorm.ErrRecordNotFound
			}
		}
		if result.FinalStatus == "success" {
			return cleanupguard.TransferImportedReferencesToVersions(tx)
		}
		return nil
	})
}

func versionReferenceScopes(result *model.VersionInfo) []string {
	image := result.ImageName
	if image == "" && result.DeliveredType == "image" {
		image = result.DeliveredPath
	}
	scopes := cleanupguard.ReferenceScopesForImage(image)
	if len(scopes) == 0 {
		return nil
	}
	for _, selected := range []string{result.CNBBuilderImage, result.CNBRunImage} {
		if selected == "" {
			continue
		}
		selectedScopes := cleanupguard.ReferenceScopesForImage(selected)
		if len(selectedScopes) == 0 {
			return nil
		}
		scopes = append(scopes, selectedScopes...)
	}
	return scopes
}

// VersionInfoDaoImpl VersionInfoDaoImpl
type VersionInfoDaoImpl struct {
	DB *gorm.DB
}

// ListSuccessfulOnes r-
func (c *VersionInfoDaoImpl) ListSuccessfulOnes() ([]*model.VersionInfo, error) {
	// TODO: group by service id and limit each group
	var versoins []*model.VersionInfo
	if err := c.DB.Where("final_status=?", "success").Find(&versoins).Error; err != nil {
		return nil, err
	}
	return versoins, nil
}

// ListByServiceIDStatus returns a list of versions based on the given serviceID and finalStatus.
func (c *VersionInfoDaoImpl) ListByServiceIDStatus(serviceID string, finalStatus *bool) ([]*model.VersionInfo, error) {
	db := c.DB.Where("service_id=?", serviceID)
	if finalStatus != nil {
		db = db.Where("final_status=?", "success")
	}
	var versoins []*model.VersionInfo
	if err := db.Find(&versoins).Error; err != nil {
		return nil, pkgerr.Wrap(err, "list versions")
	}
	return versoins, nil
}

// GetVersionByEventID get version by event id
func (c *VersionInfoDaoImpl) GetVersionByEventID(eventID string) (*model.VersionInfo, error) {
	var result model.VersionInfo
	if err := c.DB.Where("event_id=?", eventID).Find(&result).Error; err != nil {
		if err == gorm.ErrRecordNotFound {
			//return messageRaw, nil
		}
		return nil, err
	}
	return &result, nil
}

// GetVersionByDeployVersion get version by deploy version
func (c *VersionInfoDaoImpl) GetVersionByDeployVersion(version, serviceID string) (*model.VersionInfo, error) {
	var result model.VersionInfo
	if err := c.DB.Where("build_version =? and service_id = ?", version, serviceID).Find(&result).Error; err != nil {
		return nil, err
	}
	return &result, nil
}

// GetVersionByServiceID get versions by service id
// only return success version info
func (c *VersionInfoDaoImpl) GetVersionByServiceID(serviceID string) ([]*model.VersionInfo, error) {
	var result []*model.VersionInfo
	if err := c.DB.Where("service_id=? and final_status=?", serviceID, "success").Find(&result).Error; err != nil {
		return nil, err
	}
	return result, nil
}

// GetLatestScsVersion returns the latest versoin that the final_status is 'success'.
func (c *VersionInfoDaoImpl) GetLatestScsVersion(sid string) (*model.VersionInfo, error) {
	var result model.VersionInfo
	if err := c.DB.Where("service_id=? and final_status='success'", sid).Last(&result).Error; err != nil {
		return nil, err
	}
	return &result, nil
}

// GetAllVersionByServiceID get all versions by service id, not only successful
func (c *VersionInfoDaoImpl) GetAllVersionByServiceID(serviceID string) ([]*model.VersionInfo, error) {
	var result []*model.VersionInfo
	if err := c.DB.Where("service_id=?", serviceID).Find(&result).Error; err != nil {
		return nil, err
	}
	return result, nil
}

// DeleteVersionInfo delete version
func (c *VersionInfoDaoImpl) DeleteVersionInfo(obj *model.VersionInfo) error {
	if err := c.DB.Delete(obj).Error; err != nil {
		return err
	}
	return nil
}

// DeleteFailureVersionInfo delete failure version
func (c *VersionInfoDaoImpl) DeleteFailureVersionInfo(timePoint time.Time, status string, serviceIDs []string) error {
	if err := c.DB.Where("service_id in (?) and create_time  < ? and final_status = ?", serviceIDs, timePoint, status).Delete(&model.VersionInfo{}).Error; err != nil {
		return err
	}
	return nil
}

// GetServicesAndCount 获取镜像版本超过指定数量的serviceID和版本总数
func (c *VersionInfoDaoImpl) GetServicesAndCount(finalStatus string, count uint) ([]*model.VersionInfoCount, error) {
	var result []*model.VersionInfoCount
	if err := c.DB.Table("tenant_service_version").
		Select("service_id, COUNT(*) as count").
		Where("final_status = ?", finalStatus).
		Group("service_id").
		Having("COUNT(*) > ?", count).
		Scan(&result).Error; err != nil {
		return nil, err
	}
	return result, nil
}

// SearchExpireVersionInfo 查询过期的成功版本信息，按 id 升序取最旧的 count 条
func (c *VersionInfoDaoImpl) SearchExpireVersionInfo(serviceID string, count uint) ([]*model.VersionInfo, error) {
	var result []*model.VersionInfo
	if err := c.DB.Where("service_id=? AND final_status=?", serviceID, "success").Order("id ASC").Limit(count).Find(&result).Error; err != nil {
		return nil, err
	}
	return result, nil
}

// ListVersionsByComponentIDs -
func (c *VersionInfoDaoImpl) ListVersionsByComponentIDs(componentIDs []string) ([]*model.VersionInfo, error) {
	var result []*model.VersionInfo
	if err := c.DB.Where("service_id in (?) and final_status=?", componentIDs, "success").Find(&result).Error; err != nil {
		return nil, pkgerr.Wrap(err, "list versions by componentIDs")
	}
	return result, nil
}

// truncateVersionCommitMsg keeps the existing byte limit without splitting UTF-8 characters.
func truncateVersionCommitMsg(message string) string {
	const maxBytes = 1024
	if len(message) <= maxBytes {
		return message
	}
	end := maxBytes
	for end > 0 && !utf8.RuneStart(message[end]) {
		end--
	}
	return message[:end]
}
