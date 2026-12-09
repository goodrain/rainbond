#include <sqlite3.h>
#include <stdio.h>
#include <string.h>
static int conflict(void *ctx,int code,sqlite3_changeset_iter *it){(void)ctx;(void)code;(void)it;return SQLITE_CHANGESET_ABORT;}
int main(void){
 sqlite3 *a=0,*b=0;sqlite3_session *s=0;void *changes=0;int n=0;
 if(sqlite3_open(":memory:",&a)||sqlite3_open(":memory:",&b))return 1;
 const char *schema="create table items(id integer primary key,value text);";
 if(sqlite3_exec(a,schema,0,0,0)||sqlite3_exec(b,schema,0,0,0))return 2;
 if(sqlite3session_create(a,"main",&s)||sqlite3session_attach(s,"items"))return 3;
 if(sqlite3_exec(a,"insert into items values(1,'fixture'),(2,'ordinary'); update items set value='updated' where id=2;",0,0,0))return 4;
 if(sqlite3session_changeset(s,&n,&changes)||n<=0)return 5;
 if(sqlite3changeset_apply(b,n,changes,0,conflict,0))return 6;
 sqlite3_stmt *stmt=0;if(sqlite3_prepare_v2(b,"select count(*) from items",-1,&stmt,0)||sqlite3_step(stmt)!=SQLITE_ROW||sqlite3_column_int(stmt,0)!=2)return 7;
 sqlite3_finalize(stmt);sqlite3_free(changes);sqlite3session_delete(s);sqlite3_close(a);sqlite3_close(b);
 puts("Session/preupdate normal changeset creation and apply passed");return 0;
}
