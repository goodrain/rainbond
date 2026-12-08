from pathlib import Path
import sqlite3,json,sys
root=Path(sys.argv[1]);root.mkdir(parents=True,exist_ok=True)
con=sqlite3.connect(root/'new.sqlite')
version=con.execute('select sqlite_version(),sqlite_source_id()').fetchone()
assert version[0]=='3.54.1' and '555e07ef33f69a0957d24d8e555b702464a131d6f1607f4c3c1e4551e8e6ca76' in version[1]
assert con.execute('pragma journal_mode=WAL').fetchone()[0]=='wal'
con.execute('create table if not exists t(id integer primary key,v text)');con.executemany('insert into t(v) values(?)',[('one',),('two',),('three',)])
con.execute('delete from t order by id limit 1');assert con.execute('select count(*) from t').fetchone()[0]==2
for module in ('fts3','fts4','fts5'):
 con.execute(f'create virtual table {module}_probe using {module}(content)');con.execute(f'insert into {module}_probe values(?)',('ordinary fixture text',));assert con.execute(f"select count(*) from {module}_probe where {module}_probe match 'fixture'").fetchone()[0]==1
con.execute('create virtual table spatial using rtree(id,x1,x2)');con.execute('insert into spatial values(1,0,2)');assert con.execute('select count(*) from spatial where x1<=1 and x2>=1').fetchone()[0]==1
assert con.execute("select json_extract('{\"x\":4}', '$.x'),sqrt(9),soundex('hello')").fetchone()==(4,3.0,'H400')
assert con.execute('pragma secure_delete').fetchone()[0]==1
assert con.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)==250000
con.enable_load_extension(True);con.enable_load_extension(False)
con.commit();con.execute('pragma wal_checkpoint(TRUNCATE)')
backup=sqlite3.connect(root/'backup.sqlite');con.backup(backup);assert backup.execute('select count(*) from t').fetchone()[0]==2;backup.close()
options={r[0] for r in con.execute('pragma compile_options')}
required={'ENABLE_FTS3','ENABLE_FTS4','ENABLE_FTS5','ENABLE_SESSION','ENABLE_PREUPDATE_HOOK','ENABLE_COLUMN_METADATA','ENABLE_UPDATE_DELETE_LIMIT','ENABLE_RTREE','ENABLE_DBSTAT_VTAB','ENABLE_DBPAGE_VTAB','ENABLE_STMTVTAB','ENABLE_UNLOCK_NOTIFY','ENABLE_LOAD_EXTENSION','SECURE_DELETE','MAX_VARIABLE_NUMBER=250000'};assert required<=options,required-options
result={'Python':sys.version.split()[0],'sqlite_version':version[0],'source_id':version[1],'compile_options':sorted(options),'ordinary_SQL_WAL_FTS_session_flags_URI_backup_passed':True,'actual_loaded_library_version_checked':True,'customer_data_or_service_used':False}
con.close()
if len(sys.argv)>2 and sys.argv[2]=='sql-only':
 Path(root/'probe-result.json').write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result));raise SystemExit(0)
# A minimal real Django ORM uses the same loaded sqlite3 module; no application config or secret is imported.
from django.conf import settings
settings.configure(DATABASES={'default':{'ENGINE':'django.db.backends.sqlite3','NAME':str(root/'orm.sqlite')}},INSTALLED_APPS=[],USE_TZ=True)
import django;django.setup()
from django.db import models,connection
class Item(models.Model):
 name=models.CharField(max_length=32)
 payload=models.JSONField()
 class Meta:app_label='maintenance_probe'
with connection.schema_editor() as editor:editor.create_model(Item)
Item.objects.create(name='fixture',payload={'value':3});assert Item.objects.filter(payload__value=3).count()==1
Item.objects.filter(name='fixture').update(payload={'value':4});assert Item.objects.get(name='fixture').payload=={'value':4}
result['Django']=django.get_version();result['Django_schema_JSON_CRUD_passed']=True
Path(root/'probe-result.json').write_text(json.dumps(result,indent=2)+'\n');print(json.dumps({'Python':result['Python'],'Django':result['Django'],'sqlite_version':result['sqlite_version'],'SQL_WAL_FTS_URI_backup_and_Django_ORM':'passed'},indent=2))
