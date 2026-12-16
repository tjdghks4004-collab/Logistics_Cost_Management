import {DatabaseSync} from 'node:sqlite';
import {resolve} from 'node:path';
import {existsSync} from 'node:fs';
const [username,hubId]=process.argv.slice(2),path=process.env.LOGISTICS_DB_PATH||resolve('data/logistics.sqlite');
if(!username||!/^[a-f0-9-]{36}$/.test(hubId||'')||!existsSync(path))throw Error('Usage: LOGISTICS_DB_PATH=/existing/db node link-hub-account.mjs <local-username> <hub-user-uuid>');
const db=new DatabaseSync(path);db.exec('PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000; BEGIN IMMEDIATE');
try{
 const user=db.prepare('SELECT id FROM users WHERE username=?').get(username);if(!user)throw Error('Existing local account not found');
 if(db.prepare('SELECT 1 FROM hub_accounts WHERE hub_id=? OR user_id=?').get(hubId,user.id))throw Error('Account is already linked; automatic merging is disabled');
 db.prepare('INSERT INTO hub_accounts(hub_id,user_id) VALUES(?,?)').run(hubId,user.id);
 db.prepare('DELETE FROM sessions WHERE user_id=?').run(user.id);
 db.prepare('UPDATE users SET active=1 WHERE id=?').run(user.id);
 db.prepare('INSERT INTO audit(at,actor,action,details) VALUES(?,?,?,?)').run(new Date().toISOString(),'host-admin','hub-account-linked',JSON.stringify({hubId,userId:user.id,username}));
 db.exec('COMMIT');console.log('Linked existing account; drafts and business data preserved.');
}catch(e){db.exec('ROLLBACK');throw e;}finally{db.close();}
