//go:build !cgo

package mysql

// The SQLite driver cannot open a database without cgo; its error types are
// also absent. Other database drivers still support catalog synchronization.
func isCNBCatalogSQLiteUniqueConflict(error) bool { return false }
