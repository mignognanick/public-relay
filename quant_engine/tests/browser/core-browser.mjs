import { chromium, webkit, devices, expect } from '@playwright/test';
import { mkdirSync, writeFileSync } from 'node:fs';
const output='outputs/core-relay-verification';mkdirSync(output,{recursive:true});
const capture = process.env.QE_CAPTURE_SCREENSHOTS === '1';
const screenshot = (page, options) => capture ? page.screenshot(options) : Promise.resolve();
const results=[];
for(const mode of ['desktop','iphone']){
  const browser=await (mode==='iphone'?webkit:chromium).launch({headless:true});
  const context=await browser.newContext(mode==='iphone'?devices['iPhone 13']:{viewport:{width:1440,height:1100}});
  const page=await context.newPage(),errors=[];
  page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(()=>document.addEventListener('securitypolicyviolation',e=>{
    window.cspViolations=(window.cspViolations||[]).concat(e.violatedDirective);
  }));
  try{
    await page.goto('http://127.0.0.1:8766/');
    await page.locator('[name=password]').fill('backtesting-local-test-token-123456789');
    await page.getByRole('button',{name:'Open relay'}).click();
    await expect(page.locator('#workspace')).toBeVisible();
    await expect(page.locator('nav button')).toHaveCount(4);
    await expect(page.locator('#content')).toContainText('Regime missing');
    await expect(page.locator('#content')).toContainText('disconnected or stale');
    const fit=async()=>expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBeTruthy();
    await fit();
    await screenshot(page, {path:output+'/'+mode+'-home-dark.png',fullPage:true});
    await page.locator('#theme').click();
    await screenshot(page, {path:output+'/'+mode+'-home-light.png',fullPage:true});
    await page.getByRole('button',{name:'Strategies',exact:true}).click();
    const registration=page.getByText('Register a strategy',{exact:true});
    if(!await registration.evaluate(e=>e.parentElement.open))await registration.click();
    const form=page.locator('[data-form=strategy]').first();
    await form.locator('[name=id]').fill('browser-'+mode);
    await form.locator('[name=name]').fill('Disposable browser strategy');
    await form.getByRole('button',{name:'Save strategy'}).click();
    await expect(page.getByRole('button',{name:'Webhook templates'}).last()).toBeVisible();
    await page.getByRole('button',{name:'Webhook templates'}).last().click();
    await expect(page.locator('#template-text')).toContainText('SAME_UNIQUE_ENTRY_ID');
    await page.locator('#close-template').click();
    for(const name of ['Home','Strategies','Activity','Settings']){
      await page.locator('nav').getByRole('button',{name,exact:true}).click();
      await expect(page.locator('#page-title')).toHaveText(name);await fit();
      await screenshot(page, {path:output+'/'+mode+'-'+name.toLowerCase()+'.png',fullPage:true});
    }
    await page.locator('#logout').click();
    await expect(page.locator('#workspace')).toBeHidden();
    expect(errors).toEqual([]);
    if (!capture) expect(await page.evaluate(()=>window.cspViolations||[])).toEqual([]);
    results.push({mode,status:'passed'});
  }catch(error){
    results.push({mode,status:'failed',error:String(error)});
    await screenshot(page, {path:output+'/'+mode+'-failure.png',fullPage:true}).catch(()=>{});
    throw error;
  }finally{
    writeFileSync(output+(capture?'/screenshots-results.json':'/results.json'),JSON.stringify(results,null,2));
    await browser.close();
  }
}
writeFileSync(output+(capture?'/screenshots-results.json':'/results.json'),JSON.stringify(results,null,2));
console.log(results);
