// Local integration test. Minimal DOM, actual released script and HTTP service.
import {spawn} from 'node:child_process'
import {once} from 'node:events'
import {readFileSync} from 'node:fs'
import assert from 'node:assert/strict'
import {runInNewContext} from 'node:vm'
import {setTimeout as pause} from 'node:timers/promises'
const app=spawn('python3',['devcheck.py','--no-browser'])
try {
 const url=new URL(String((await once(app.stdout,'data'))[0]).trim())
 const html=await (await fetch(url)).text()
 assert.equal(html,readFileSync('ui.html','utf8'))
 const fields={}
 function node(){return {dataset:{},value:'',append(){},replaceChildren(){}}}
 for(const [,id,value] of html.matchAll(/id="(\w+)"[^>]*?(?:value="(\d+)"[^>]*)?>/g)) fields[id]={...node(),value:value||''}
 let poll
 runInNewContext(html.split('<script>')[1].split('</script>')[0],{
   document:{getElementById:id=>fields[id],createElement:node},
   location:url,setInterval:fn=>poll=fn,
   fetch:(path,o)=>fetch(new URL(path,url),{...o,headers:{...o.headers,Origin:url.origin}})
 })
 async function waitFor(phase){
   for(let i=0;i<80;i++){
     await pause(50);await poll()
     if(fields.phase.textContent.startsWith(phase))return
   }
   throw Error(fields.error.textContent||fields.phase.textContent)
 }
 await waitFor('待機中')
 await fields.loop.onclick()
 for(let i=0;i<2;i++){
   await waitFor('承認待ち')
   assert.equal(fields.approval.hidden,false)
   assert.equal(fields.result.textContent,i?'合格':'失敗')
   await fields.approve.onclick()
 }
 await waitFor('検証終了')
 console.log(fields.history.textContent)
 assert.match(fields.history.textContent,/合格　0, 0/)
 await fields.check.onclick()
 await waitFor('検証終了')
 assert.equal(fields.result.textContent,'合格')
} finally {app.kill('SIGINT')}
