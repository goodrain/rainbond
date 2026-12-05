//go:build cgo

package mysql

import (
	"errors"

	"github.com/mattn/go-sqlite3"
)

func isCNBCatalogSQLiteUniqueConflict(err error) bool {
	var sqliteError sqlite3.Error
	return errors.As(err, &sqliteError) && (sqliteError.ExtendedCode == sqlite3.ErrConstraintUnique || sqliteError.ExtendedCode == sqlite3.ErrConstraintPrimaryKey)
}
