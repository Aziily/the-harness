// Real Chromium regression for the shared global model label (offline synthetic API).
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { readFile, mkdtemp, rm } from 'node:fs/promises'
import { createServer } from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'

const chrome = process.env.HARNESS_TEST_CHROME
const staticRoot = new URL('../packages/app/ui/static/', import.meta.url)
const fixture = `<!doctype html><html lang="en"><meta charset="utf-8">
<link rel="stylesheet" href="/tokens.css"><link rel="stylesheet" href="/app.css">
<div class="app"><main id="profile"></main><div id="wizard"></div></div>
<output id="result">RUNNING</output>
<script type="module">
import * as profile from '/js/pages/profile.js'
import { openBotWizard } from '/js/bot_wizard.js'
import { setLanguage } from '/js/i18n.js'
const $ = s => document.querySelector(s)
const local = {id:'local',provider:'ollama',model:'local-model',model_name:'Local model'}
let llm = {provider:'openrouter',model:'deepseek/deepseek-v4.1-flash',ready:false}
let chosen = ''
const app = {identity:{id:'default',name:'Default'},identities:[{id:'default',name:'Default'}],
    switchIdentity:async()=>{},reloadIdentities:async()=>{},refresh:async()=>{},modelHint:()=>{}}
async function api(path) {
    if (path === '/api/app') return {llm}
    if (path === '/api/app/models') return {models:[local]}
    if (path === '/api/app/persona') return {files:[]}
    if (path === '/api/app/elsewhere') return {found:[]}
    return {}
}
window.fetch = async url => Response.json(await api(new URL(url, location.href).pathname))
const ctx = {id:'default',name:'Default',app,get:api,value:key=>key==='agent.model'?chosen:'',setting:()=>''}
const check = (cond,msg) => { if(!cond) throw new Error(msg) }
try {
    setLanguage('en')
    for (const theme of ['light','dark']) {
        document.documentElement.dataset.theme = theme
        llm = {provider:'openrouter',model:'deepseek/deepseek-v4.1-flash',ready:false}
        chosen = ''
        $('#profile').innerHTML = await profile.draw(ctx)
        check($('[data-own-model]').textContent.includes('Follow global default (Not set)'),theme+': profile')
        await openBotWizard(app,{mode:'new',existingDialog:$('#wizard')})
        check($('[data-model]').textContent.includes('Follow global default (Not set)'),theme+': wizard')
        chosen = 'local'
        $('#profile').innerHTML = await profile.draw(ctx)
        check($('[data-own-model]').textContent.includes('Local model'),theme+': explicit override')
        chosen = ''
        llm = {...local,ready:true}
        $('#profile').innerHTML = await profile.draw(ctx)
        check($('[data-own-model]').textContent.includes('Follow global default (Local model)'),theme+': ready default')
        await openBotWizard(app,{mode:'new',existingDialog:$('#wizard')})
        check($('[data-model]').textContent.includes('Follow global default (Local model)'),theme+': ready wizard')
    }
    $('#result').textContent = 'PASS'
} catch (error) { $('#result').textContent = 'FAIL: '+error.stack }
</script>`

test('Chromium renders only usable global defaults in profile and wizard, both themes', { skip: !chrome }, async () => {
    const server = createServer(async (req, res) => {
        const pathname = new URL(req.url || '/', 'http://127.0.0.1').pathname
        if (pathname === '/fixture.html') {
            res.writeHead(200, {'Content-Type':'text/html; charset=utf-8'})
            return res.end(fixture)
        }
        try {
            const rel = pathname.replace(/^\/+/, '')
            const data = await readFile(new URL(rel, staticRoot))
            const mime = rel.endsWith('.js') ? 'text/javascript' : rel.endsWith('.css') ? 'text/css' : 'application/octet-stream'
            res.writeHead(200, {'Content-Type':mime})
            res.end(data)
        } catch { res.writeHead(404); res.end('not found') }
    })
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
    const userData = await mkdtemp(join(tmpdir(), 'harness-model-chrome-'))
    try {
        const result = await new Promise((resolve, reject) => {
            const child = spawn(chrome, ['--headless=new','--disable-gpu','--no-first-run','--disable-extensions',
                '--window-size=1280,800','--virtual-time-budget=6000','--dump-dom',
                `--user-data-dir=${userData}`, ...(process.env.HARNESS_TEST_CHROME_OUTER_SANDBOX === '1' ? ['--no-sandbox'] : []),
                `http://127.0.0.1:${server.address().port}/fixture.html`])
            let out = '', err = ''
            child.stdout.on('data', c => { out += c })
            child.stderr.on('data', c => { err += c })
            child.on('error', reject)
            child.on('close', code => resolve({code,out,err}))
        })
        assert.equal(result.code, 0, result.err)
        assert.equal(result.out.match(/<output id="result">([\s\S]*?)<\/output>/)?.[1], 'PASS', result.out.slice(-2500))
    } finally {
        server.close()
        await rm(userData,{recursive:true,force:true}).catch(()=>{})
    }
})
