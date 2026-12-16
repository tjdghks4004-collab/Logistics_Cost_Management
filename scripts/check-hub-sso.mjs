// Disposable integration check against a local checkout of SCM_WORK_HUB.
// HUB_SOURCE_ROOT=/path/to/SCM_WORK_HUB node scripts/check-hub-sso.mjs
import assert from 'node:assert/strict';
import {mkdtempSync,rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join,resolve} from 'node:path';
import {pathToFileURL} from 'node:url';
import {createApp as logisticsApp} from '../server.mjs';
if(!process.env.HUB_SOURCE_ROOT)throw Error('Set HUB_SOURCE_ROOT to the HUB checkout');
const root=resolve(process.env.HUB_SOURCE_ROOT),{createApp:hubApp}=await import(pathToFileURL(join(root,'server.mjs'))),{openStore}=await import(pathToFileURL(join(root,'store.mjs')));
const dir=mkdtempSync(join(tmpdir(),'scm-sso-')),dbPath=join(dir,'hub.sqlite'),store=openStore(dbPath),secret='integration-test-only-'.repeat(3),clients={logistics:{secret,callback:'http://127.0.0.1:1/auth/hub/callback'}};
const hub=hubApp({dbPath,secureCookies:false,ssoClients:clients});await new Promise(r=>hub.listen(0,'127.0.0.1',r));const hubOrigin='http://127.0.0.1:'+hub.address().port;
const logistics=logisticsApp({dbPath:join(dir,'logistics.sqlite'),secureCookies:false,hub:{origin:hubOrigin,secret}});await new Promise(r=>logistics.server.listen(0,'127.0.0.1',r));const origin='http://127.0.0.1:'+logistics.server.address().port;clients.logistics.callback=origin+'/auth/hub/callback';
const req=(url,body,headers={})=>fetch(url,{method:body?'POST':'GET',headers:{...(body?{'Content-Type':'application/json',Origin:new URL(url).origin}:{}),...headers},body:body?JSON.stringify(body):undefined,redirect:'manual'});
try{
 const registration=await req(hubOrigin+'/api/register',{username:'owner',password:'test-password-123'}),owner=await registration.json(),hubCookie=registration.headers.get('set-cookie').split(';')[0];store.ensureMaster('owner');
 const member=store.addUser('member','unused');store.setAccount(owner.user.id,member.id,{permissions:['logistics'],logisticsRole:'viewer'});const login=store.login(store.user('member')),memberCookie='hub_session='+login.token;
 // An unlinked existing namesake must not grant a new identity its drafts or role.
 logistics.db.prepare("INSERT INTO users(username,name,password_hash,role) VALUES('member','Existing namesake','unused','admin')").run();
 const signin=async cookie=>{
   const start=await req(origin+'/auth/hub');assert.equal(start.status,302);const stateCookie=start.headers.get('set-cookie').split(';')[0];
   const authorize=await req(start.headers.get('location'),null,{Cookie:cookie});assert.equal(authorize.status,302);
   const callback=authorize.headers.get('location');assert.equal((await req(callback,null,{Cookie:'hub_login_state=invalid'})).status,400);
   const finish=await req(callback,null,{Cookie:stateCookie});assert.equal(finish.status,302);assert.equal((await req(callback,null,{Cookie:stateCookie})).status,401);
   const serviceCookie=finish.headers.getSetCookie()[0].split(';')[0];return serviceCookie;
 };
 assert.equal((await req(origin+'/api/state')).status,401);
 assert.equal((await req(origin+'/api/login',{username:'member',password:'anything'})).status,403);
 const cookie=await signin(memberCookie);let me=await (await req(origin+'/api/me',null,{Cookie:cookie})).json();assert.equal(me.user.role,'viewer');assert.equal(me.user.username,'member');assert.notEqual(me.user.id,1);
 assert.equal((await req(origin+'/api/users',null,{Cookie:cookie})).status,403);
 store.setAccount(owner.user.id,member.id,{logisticsRole:'editor'});me=await (await req(origin+'/api/me',null,{Cookie:cookie})).json();assert.equal(me.user.role,'editor');
 store.setAccount(owner.user.id,member.id,{permissions:[]});const denied=await req(origin+'/api/state',null,{Cookie:cookie});assert.equal(denied.status,403);assert.equal((await denied.json()).reauth,true);
 store.setAccount(owner.user.id,member.id,{permissions:['logistics'],active:false});assert.equal((await req(origin+'/api/me',null,{Cookie:cookie})).status,403);
 store.setAccount(owner.user.id,member.id,{active:true});assert.equal((await req(origin+'/api/me',null,{Cookie:cookie})).status,403);
 const adminCookie=await signin(hubCookie),adminMe=await (await req(origin+'/api/me',null,{Cookie:adminCookie})).json();assert.equal(adminMe.user.role,'admin');
 const logout=await req(origin+'/api/logout',{}, {Cookie:adminCookie,'X-CSRF-Token':adminMe.csrf});assert.equal(logout.status,200);assert.equal((await req(hubOrigin+'/api/session',null,{Cookie:hubCookie})).status,401);
 await new Promise(r=>hub.close(r));assert.equal((await req(origin+'/api/me',null,{Cookie:cookie})).status,503);
 console.log('PASS: SSO, replay/state checks, direct API/login denial, namesake isolation, live role changes, permission revocation, deactivation, global logout and HUB outage.');
}finally{if(hub.listening)await new Promise(r=>hub.close(r));await logistics.close();store.db.close();rmSync(dir,{recursive:true});}
