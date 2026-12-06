package mysql

import (
	"errors"

	mysqldriver "github.com/go-sql-driver/mysql"
)

// Only a unique-key violation can be a successful insert by another instance.
// Connection, transaction and other constraint failures must remain failures.
func isCNBCatalogUniqueConflict(err error) bool {
	var mysqlError *mysqldriver.MySQLError
	if errors.As(err, &mysqlError) {
		return mysqlError.Number == 1062
	}
	var state interface{ SQLState() string }
	if errors.As(err, &state) {
		return state.SQLState() == "23505"
	}
	return isCNBCatalogSQLiteUniqueConflict(err)
}
