"use strict";
(() => {
  const el = k => document.getElementById("swap-" + k);
  const put = (k, v) => { if (el(k).textContent !== v) el(k).textContent = v; };
  const names = {SNDK:"闪迪", INTC:"英特尔", GOOGL:"谷歌", SOXL:"半导体 ETF", MU:"美光", ORCL:"甲骨文", NVDA:"英伟达", AMD:"超微", TSLA:"特斯拉", AAPL:"苹果"};
  const why = {stale:"行情已过期，等待新报价", sync:"同步已收盘数据中", offline:"合约暂不可用",
    mixed:"两个周期方向不一致或持平", flat:"均线粘连或波动过小", cost:"预估成本相对波动过高",
    wide:"买卖价差过大", invalid:"已触及止盈或止损区间，等待下一周期",
    watch:"等待报价进入区间", ready:"当前盘口已在入场区间内"};
  const clock = new Intl.DateTimeFormat("zh-CN", {timeZone:"Asia/Shanghai",hourCycle:"h23",hour:"2-digit",minute:"2-digit",second:"2-digit"});
  const stamp = t => clock.format(t * 1000);
  const fmt = (r,x) => {
    if (x == null) return "—";
    const n = Math.max(0, -Math.floor(Math.log10(r.tick)));
    return x.toLocaleString("en-US",{minimumFractionDigits:n,maximumFractionDigits:n});
  };
  const tone = x => x > 0 ? "up" : x < 0 ? "down" : "";
  const pct = x => x == null ? "—" : (x > 0 ? "+" : "") + (x*100).toFixed(2) + "%";
  let data = [], group = "crypto", selected = "BTC";
  const buttons = new Map();
  const tabs = document.querySelectorAll("[data-group]");
  function rowButton(r) {
    if (!buttons.has(r.symbol)) {
      const b = document.createElement("button");
      b.className = "swap-row";
      b.innerHTML = "<span><b></b><small></small></span><span><b></b><small></small></span><span></span>";
      b.children[0].firstChild.textContent = r.symbol;
      b.children[0].lastChild.textContent = names[r.symbol] || "USDT";
      b.onclick = () => {selected = r.symbol; render();};
      buttons.set(r.symbol,b);
    }
    const b = buttons.get(r.symbol);
    b.setAttribute("aria-pressed",String(r.symbol === selected));
    b.children[1].firstChild.textContent = fmt(r,r.last);
    b.children[1].lastChild.textContent = pct(r.change);
    b.children[1].lastChild.dataset.tone = tone(r.change);
    b.lastChild.textContent = r.side ? (r.status === "ready" ? "做" : "候") + (r.side > 0 ? "多" : "空") : "观望";
    b.lastChild.dataset.tone = tone(r.side);
    b.lastChild.className = r.status === "ready" ? "in-zone" : "";
    return b;
  }
  function draw(r) {
    const xs = r.series || [];
    const low = Math.min(...xs), high = Math.max(...xs);
    const d = xs.map((v,i) => (i ? "L" : "M") + (i*740/(xs.length-1)).toFixed(1) + " " + (134-120*(v-low)/(high-low || 1)).toFixed(1)).join(" ");
    el("chart").dataset.tone = tone(xs.at(-1)-xs[0]);
    el("line").setAttribute("d",d);
    el("area").setAttribute("d", d ? d + " L740 148 L0 148 Z" : "");
    const labels = d ? [0,1,2,3,4].map(i=>stamp(r.until - 300 - Math.round((4-i)*47/4)*300).slice(0,5)) : [];
    el("axis").replaceChildren(...labels.map(t=>Object.assign(document.createElement("span"),{textContent:t})));
  }
  const board = k => document.getElementById("board-"+k);
  const label = r => r.side ? (r.status==="ready" ? "做" : "等待做")+(r.side===1?"多":"空") : "观望";
  let filter="all";
  const filters=document.querySelectorAll("[data-filter]");
  for(const f of filters) f.onclick=()=>{
    filter=f.dataset.filter;
    filters.forEach(b=>b.setAttribute("aria-pressed",String(f===b)));
    render();
  };
  board("query").oninput=render;
  function spark(points,id) {
    if (!points?.length) return '<div class="empty-chart">等待数据</div>';
    const max=Math.max(...points), min=Math.min(...points);
    const color=points.at(-1)>=points[0]?"#41df99":"#ff7386";
    const d=points.map((v,i)=>(i?"L":"M")+(i*600/Math.max(1,points.length-1)).toFixed(1)+" "+(87-74*(v-min)/(max-min||1)).toFixed(1)).join(" ");
    return '<svg viewBox="0 0 600 100" preserveAspectRatio="none" aria-hidden="true"><defs><linearGradient id="'+id+'" x2="0" y2="1"><stop stop-color="'+color+'" stop-opacity=".25"/><stop offset="1" stop-color="'+color+'" stop-opacity="0"/></linearGradient></defs><path d="M0 25H600M0 50H600M0 75H600" stroke="#27324a" stroke-dasharray="2 3"/><path d="'+d+' L600 100 L0 100Z" fill="url(#'+id+')"/><path d="'+d+'" stroke="'+color+'" fill="none" stroke-width="1.8" vector-effect="non-scaling-stroke"/></svg>';
  }
  function focusSwap(sym) {
    const r=data.find(x=>x.symbol===sym);
    if(!r) return;
    group=r.group;
    selected=sym;
    tabs.forEach(t=>t.setAttribute("aria-pressed",String(t.dataset.group===group)));
    location.hash="swaps";
    render();
    requestAnimationFrame(()=>buttons.get(sym)?.scrollIntoView({block:"nearest",inline:"center"}));
  }
  board("rows").addEventListener("click", e=>{const tr=e.target.closest("tr[data-sym]"); if(tr) focusSwap(tr.dataset.sym);});
  for(const container of [board("cards"),document.getElementById("ticker-strip"),board("top")]) {
    container.addEventListener("click",e=>{const b=e.target.closest("button"); if(b) focusSwap(b.dataset.sym);});
  }
  const html=(node,value)=>{if(node._last!==value){node.innerHTML=value;node._last=value;}};
  const signedMoney=x=>(x>0?"+":"")+x.toFixed(2)+" U";
  function renderBoard(list){
    const fresh=list.filter(r=>r.at);
    board("live").textContent=fresh.length?"● LIVE":"● 同步中";
    board("live").dataset.tone=fresh.length?"up":"";
    const featured=["BTC","ETH","SNDK","SOXL"].map(s=>list.find(r=>r.symbol===s)).filter(Boolean);
    html(document.getElementById("ticker-strip"),featured.map(r=>'<button data-sym="'+r.symbol+'">'+r.symbol+' <b>'+fmt(r,r.last)+'</b> <span data-tone="'+tone(r.change)+'">'+pct(r.change)+'</span></button>').join(""));
    if(document.getElementById("board").hidden) return;
    const ready=list.filter(r=>r.status==="ready"), watch=list.filter(r=>r.status==="watch");
    const both=xs=>"做多 "+xs.filter(r=>r.side===1).length+"  /  做空 "+xs.filter(r=>r.side===-1).length;
    board("coverage").textContent=fresh.length+" / "+list.length;
    board("ready").textContent=ready.length;
    board("breakdown").textContent=both(ready);
    board("watch").textContent=watch.length;
    board("lean").textContent=both(watch);
    board("wait").textContent=list.length-ready.length-watch.length;
    board("sync").textContent="待同步或过期 "+list.filter(r=>!r.until).length+" 个";
    html(board("cards"),featured.map((r,i)=>'<button data-sym="'+r.symbol+'" class="'+(r.status==="ready"?"active":"")+'"><span><small>CH-0'+(i+1)+'</small><b>'+r.symbol+' · '+(names[r.symbol]||"永续")+'</b><i data-tone="'+tone(r.side)+'">'+label(r)+'</i></span><span><strong>'+fmt(r,r.last)+'</strong><em data-tone="'+tone(r.change)+'">'+pct(r.change)+'</em></span>'+spark(r.series,"card"+i)+'<span>4h 走势 <i>'+ (r.at?stamp(r.at):"同步中")+'</i></span></button>').join(""));
    const keyword=board("query").value.toUpperCase().trim();
    const visible=list.filter(r=>(filter==="all" || r.status===filter || r.group===filter) && (r.inst+(names[r.symbol]||"")).includes(keyword));
    const priority=r=>r.status==="ready"?0:r.status==="watch"?1:2;
    visible.sort((a,b)=>priority(a)-priority(b));
    const zone=(r,k)=>r[k]?.map(v=>fmt(r,v)).join(" – ")||"—";
    const tbody=board("rows");
    const key=visible.map(r=>r.symbol).join(",");
    if(tbody.dataset.order!==key){
      tbody.dataset.order=key;
      tbody.innerHTML=visible.map(r=>'<tr data-sym="'+r.symbol+'"><td><button>'+r.symbol+'</button></td><td></td><td></td><td></td><td></td><td></td><td></td></tr>').join("");
    }
    visible.forEach((r,i)=>{
      const cols=tbody.rows[i].cells;
      cols[1].dataset.tone=tone(r.side);
      cols[1].title=why[r.status];
      [label(r),fmt(r,r.last),zone(r,"entry"),zone(r,"take"),zone(r,"stop"),r.at?stamp(r.at):"—"].forEach((v,j)=>{
        if(cols[j+1].textContent!==v) cols[j+1].textContent=v;
      });
    });
    board("count").textContent=visible.length?"显示 "+visible.length+" 个合约 · 已到位优先 · 北京时间":"暂无符合条件的合约";
    const categories=[["已进入场区间",ready.length],["等待报价",watch.length],["趋势分歧 / 低波动",list.filter(r=>["mixed","flat"].includes(r.status)).length],["成本 / 价差过高",list.filter(r=>["cost","wide"].includes(r.status)).length],["计划失效 / 待同步",list.filter(r=>["sync","invalid","offline","stale"].includes(r.status)).length]];
    html(board("bars"),categories.map(([k,n])=>'<div><span>'+k+'<b>'+n+'</b></span><progress value="'+n+'" max="'+(list.length||1)+'"></progress></div>').join(""));
    html(board("top"),fresh.filter(r=>r.atr).sort((a,b)=>b.atr/b.last-a.atr/a.last).slice(0,3).map(r=>'<button data-sym="'+r.symbol+'">'+r.symbol+'<strong>'+(100*r.atr/r.last).toFixed(2)+'%</strong></button>').join(""));
  }

  let trial, ledger, loading=false, loadedAt=0;
  const trEl=k=>document.getElementById("trial-"+k);
  const restartBtn=document.getElementById("trial-restart"), trialNotice=document.getElementById("trial-notice");
  const observeBtn=document.getElementById("trial-observe"), observeNote=document.getElementById("trial-observe-note");
  let restarting=false, toggling=false;
  const n=x=>x==null?"—":x.toLocaleString("en-US",{minimumFractionDigits:2,maximumFractionDigits:6});
  const amt=x=>x==null?"—":signedMoney(x);
  const bj=t=>new Date(t*1000).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit",second:"2-digit",hourCycle:"h23"});
  const dir=p=>p.side===1?"多":"空";
  const pnl=x=>'<b data-tone="'+tone(x)+'">'+amt(x)+'</b>';
  const table=(k,rows)=>html(trEl(k),rows.length?rows.map(c=>'<tr>'+c.map(v=>'<td>'+v+'</td>').join("")+'</tr>').join(""):'<tr><td colspan="11">暂无记录</td></tr>');
  async function getLedger(){
    if(loading || Date.now()-loadedAt<10000) return;
    loading=true;
    try{
      const resp=await fetch("/api/okx/trial",{cache:"no-store",signal:AbortSignal.timeout(5000)});
      if(resp.ok){ledger=await resp.json();loadedAt=Date.now();}
    }catch{ledger=null;}finally{loading=false;}
  }
  async function restartTrial(){
    if(restarting || !trial?.can_restart) return;
    if(!confirm("归档当前 72 小时账本并开启新一轮独立模拟？\n\n仅模拟，不会创建或提交真实订单。")) return;
    restarting=true;
    showTrial();
    try{
      const response=await fetch("/api/okx/trial/restart",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({confirm:"restart-paper-trial"})});
      const result=await response.json().catch(()=>({}));
      if(!response.ok) throw new Error(result.error||"无法开启新一轮");
      trial=null; ledger=null; loadedAt=0;
    }catch(error){ alert("开启新一轮失败："+error.message); }
    finally{ restarting=false; showTrial(); }
  }
  restartBtn.addEventListener("click",restartTrial);
  async function toggleObserve(){
    if(toggling || !trial || trial.ended) return;
    const target=!trial.observe_only;
    const message=target
      ? "切换为观察模式？\n\n停止新开模拟仓；已有模拟仓位仍按规则退出。仅模拟，不会触及真实账户。"
      : "恢复模拟开仓？\n\n当前策略尚未验证为正期望，恢复后可能继续亏损。";
    if(!confirm(message)) return;
    toggling=true;
    showTrial();
    try{
      const response=await fetch("/api/okx/trial/observe",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({confirm:"set-observe-only",observe_only:target})});
      const result=await response.json().catch(()=>({}));
      if(!response.ok) throw new Error(result.error||"无法切换观察模式");
      if(result.state) trial=result.state;
    }catch(error){ alert("切换观察模式失败："+error.message); }
    finally{ toggling=false; showTrial(); }
  }
  observeBtn.addEventListener("click",toggleObserve);
  function showTrial(){
    const t=trial;
    const canRestart=Boolean(t && t.can_restart);
    restartBtn.hidden=!canRestart;
    restartBtn.disabled=restarting;
    restartBtn.textContent=restarting?"正在归档…":"归档并开启新一轮";
    trialNotice.hidden=!canRestart;
    observeBtn.hidden=!(t && !t.ended && t.observe_only!==undefined);
    observeBtn.disabled=toggling;
    observeBtn.textContent=toggling?"正在切换…":t?.observe_only?"恢复模拟开仓":"暂停新开仓（观察模式）";
    observeNote.hidden=!(t && t.observe_only && !t.ended);
    const fresh=t && (t.status==="已结束" || Math.abs(Date.now()/1000-t.as_of)<8);
    trEl("status").textContent=fresh?t.status:"等待刷新";
    if(!fresh){
      trEl("summary").textContent="OKX 模拟钱包 · 等待账本更新 →";
      trEl("open").replaceChildren();
      for(const k of ["open","values","chart","groups","done"]) trEl(k)._last=null;
      trEl("values").textContent="数据已过期";
      return;
    }
    const rate=t.equity==null?null:t.equity/t.principal-1;
    html(trEl("summary"),'<b>OKX · 72h 模拟</b><span>权益 '+(t.equity==null?"—":t.equity.toFixed(2)+" U")+'</span><span data-tone="'+tone(rate)+'">收益率 '+pct(rate)+'</span><span>胜率 '+pct(t.win_rate)+' · '+t.count+' 笔</span><span>持仓 '+t.positions.length+' / '+t.max_positions+' →</span>');
    if(document.getElementById("trial").hidden) return;
    if(ledger && ledger.start !== t.start) { ledger=null; loadedAt=0; }
    getLedger();
    trEl("title").textContent=t.principal+" USDT · 72 小时自主模拟";
    trEl("run").textContent=bj(t.start)+" 至 "+bj(t.end)+" · 更新 "+stamp(t.as_of);
    trEl("progress").value=Math.min(1,(t.as_of-t.start)/(t.end-t.start));
    const items=[
      ["总权益 · USDT",t.equity?.toFixed(2)??"待报价","收益率 "+pct(rate)],
      ["已平仓净盈亏",pnl(t.net),"浮动 "+amt(t.equity==null?null:t.equity-t.balance)],
      ["盈利率 / 亏损率",pct(t.win_rate)+" / "+pct(t.loss_rate),t.wins+" 胜 · "+t.losses+" 负 · "+t.flat+" 平"],
      ["最大回撤",pct(t.drawdown),"峰值 "+t.peak.toFixed(2)+" U"]];
    html(trEl("values"),items.map(([a,b,c])=>'<div><span>'+a+'</span><strong>'+b+'</strong><small>'+c+'</small></div>').join(""));
    const curve=ledger?.curve?.map(r=>r[1])||[];
    html(trEl("chart"),curve.length>1?spark(curve,"trialFill"):"等待权益曲线");
    trEl("info").textContent="保证金 "+t.margin.toFixed(2)+" U · 已平仓手续费 "+t.fees.toFixed(3)+" U · 采样中断 "+t.gaps+" 次 · 跨期费用待核 "+t.unverified+" 笔"+(t.spec?" · 规则 "+t.spec:"");
    trEl("open-title").textContent="当前持仓 · "+t.positions.length+" / "+t.max_positions;
    table("open",t.positions.map(p=>[p.symbol,dir(p),p.leverage+"×",n(p.entry),n(p.current),n(p.take),n(p.stop),n(p.margin),pnl(p.floating)]));
    trEl("skips").textContent=Object.entries(t.reasons).map(([s,r])=>s+" · "+r).join(" ｜ ");
    const closed=ledger?.trades?.filter(p=>p.closed)||[];
    if(ledger && closed.length<t.count) loadedAt=0;
    const merged=new Map([...t.history,...closed].map(p=>[p.id,p]));
    table("done",[...merged.values()].sort((a,b)=>b.closed-a.closed).map(p=>[p.symbol,dir(p),p.leverage+"×",bj(p.opened),bj(p.closed),n(p.entry),n(p.exit),p.fees.toFixed(4),pnl(p.net),pct(p.net/p.margin),p.reason]));
    table("groups",[...t.directions,...t.groups].map(p=>[p.symbol,p.leverage?p.leverage+"×":"—",p.count,[p.wins,p.losses,p.flat].join(" / "),pct(p.win_rate),pct(p.loss_rate),pnl(p.net)]));
  }

  function render() {
    showTrial();
    const now=Date.now()/1000;
    const list=data.map(r=>{
      if ((r.expires_at && (now >= r.expires_at || now < r.at-1)) || (r.until && now >= r.until))
        return {symbol:r.symbol,inst:r.inst,group:r.group,status:r.until && now >= r.until ? "sync":"stale"};
      return r;
    });
    renderBoard(list);
    const rows=list.filter(r=>r.group===group);
    const nodes=rows.map(rowButton);
    if (el("items").firstChild !== nodes[0]) el("items").replaceChildren(...nodes);
    const r=rows.find(x=>x.symbol===selected) || {symbol:selected,status:"sync"};
    const name=names[r.symbol];
    put("symbol",(name ? name+" · ":"") + (r.inst || selected+"-USDT-SWAP"));
    put("feed",r.at ? "● 实时  "+stamp(r.at) : "等待行情");
    el("feed").dataset.tone=r.at ? "up":"";
    put("last",fmt(r,r.last));
    put("change",pct(r.change)+"  24h");
    el("change").dataset.tone=tone(r.change);
    put("book","买一 "+fmt(r,r.bid)+"  /  卖一 "+fmt(r,r.ask));
    draw(r);
    put("time",r.until ? stamp(r.until)+" 更新" : "每 5 分钟更新");
    put("action",r.side ? (r.status==="ready" ? "做" : "等待做")+(r.side===1?"多":"空") : "观望");
    el("action").dataset.tone=tone(r.side);
    put("why",why[r.status] || "等待数据");
    for (const key of ["entry","take","stop"]) put(key,r[key]?.map(x=>fmt(r,x)).join(" – ") || "—");
    const trend=v=>v>0?"偏多":v<0?"偏空":"—";
    const facts=["5m  "+trend(r.short),"15m  "+trend(r.long),"ATR  "+fmt(r,r.atr),"估计盈亏比  "+(r.ratio ? r.ratio.toFixed(2)+" : 1" : "—")];
    el("factors").replaceChildren(...facts.map(t=>Object.assign(document.createElement("span"),{textContent:t})));
  }
  for (const t of tabs) t.onclick=()=>{
    if(group===t.dataset.group) return;
    group=t.dataset.group;
    selected=group==="crypto"?"BTC":"SNDK";
    for (const tab of tabs) tab.setAttribute("aria-pressed",String(tab===t));
    render();
    el("items").scrollTo(0,0);
  };
  window.updateSwaps = (rows, state) => {
    trial=state;
    data=rows || data.map(({symbol,inst,group})=>({symbol,inst,group,status:"stale"}));
    render();
  };
  setInterval(()=>{render();},1000);
  window.addEventListener("hashchange",render);
  document.addEventListener("visibilitychange",render);
})();
