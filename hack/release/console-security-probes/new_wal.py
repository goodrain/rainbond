import sqlite3,sys,json
c=sqlite3.connect(sys.argv[1]);assert sqlite3.sqlite_version=='3.54.1';assert c.execute('select * from saved').fetchall()==[(1,'18.20.8','preserved')];c.execute("insert into saved values(2,'24.23.0','new-synthetic-row')");c.commit();print(json.dumps({'version':sqlite3.sqlite_version,'old_saved_parameters_preserved':True}));c.close()
