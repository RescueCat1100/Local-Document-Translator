"use strict";
const $ = id => document.getElementById(id);
const jobs = new Map();
const terminal = new Set(["completed","completed_with_warnings","failed","cancelled"]);
const statusNames = {pending:"Queued",processing:"Processing",completed:"Completed",completed_with_warnings:"Review needed",failed:"Failed",cancelled:"Cancelled"};
const phases = {pending:"Waiting for worker",converting:"Converting PDF to Word",extracting:"Extracting text",paragraphs:"Translating text",validating:"Checking translation",planning:"Analysing formatting",anchors:"Restoring inline formatting",reconstruction:"Reconstructing document",verifying:"Verifying document",finished:"Finished"};
let languages = {}, models = [], installed = [], online = false, selectedFile = null;
function storageRead(){ try { return JSON.parse(localStorage.getItem("translation.jobs.v1") || "[]"); } catch { return []; } }
function storageWrite(){ try { localStorage.setItem("translation.jobs.v1", [...jobs.keys()].slice(0,50)); } catch {} }
async function api(url, options){ const r=await fetch(url,options); let data; try{data=await r.json();}catch{data={};} if(!r.ok) throw Object.assign(new Error(typeof data.detail==="string"?data.detail:"Request failed"),{status:r.status}); return data; }
function setFile(file){ selectedFile=file||null; $("file-label").textContent=file?file.name:"Drop a Word or PDF document here"; $("file-note").textContent=file?(file.size/1024/1024).toFixed(2)+" MiB · "+(file.name.toLowerCase().endsWith(".pdf")?"PDF → Word":"Word document"):"DOCX or PDF files up to 25 MiB · Word output"; }
function option(value,label){const el=document.createElement("option");el.value=value;el.textContent=label;return el;}
function modelNote(){ const m=models.find(x=>x.id===$("model").value); if(!m)return; $("model-note").textContent=!online?"Ollama is not reachable. Start it before submitting.":installed.includes(m.ollama_name)?"Installed and ready to use.":"Model not listed by Ollama. Pull the selected model first."; }
async function ping(){ try {const h=await api("/api/health");online=h.ollama==="online";installed=h.installed_models||[];$("health").className="health "+(online?"online":"offline");$("health").lastChild.textContent=online?" Ollama online":" Ollama unavailable";} catch{$("health").className="health offline";$("health").lastChild.textContent=" Backend unreachable";online=false;}modelNote(); }
function warningText(w){const parts=[];if(w.terminology_missing)parts.push(w.terminology_missing+" preferred terms need review");if(w.flagged_segments)parts.push(w.flagged_segments+" text segments flagged for review");if(w.skipped_paragraphs)parts.push(w.skipped_paragraphs+" unsupported or unfitted text blocks retained");if(w.pdf_conversion_coverage_warning)parts.push("PDF conversion text differs from source; review the converted document");if(w.pdf_conversion_pages_without_native_text)parts.push(w.pdf_conversion_pages_without_native_text+" source pages without native text (OCR not supported)");if(w.pdf_pages_without_native_text)parts.push(w.pdf_pages_without_native_text+" pages without native text (OCR not supported)");if(w.pdf_overflow_blocks)parts.push(w.pdf_overflow_blocks+" blocks could not fit; original text retained");if(w.pdf_mixed_style_blocks)parts.push(w.pdf_mixed_style_blocks+" blocks have simplified inline styling");if(w.pdf_reduced_font_blocks)parts.push(w.pdf_reduced_font_blocks+" PDF blocks use smaller fonts");if(w.unresolved_formatting_anchors)parts.push(w.unresolved_formatting_anchors+" inline formatting anchors unresolved");if(w.notation_warnings)parts.push(w.notation_warnings+" mathematical notation warnings");if(w.formatting_inference_failures)parts.push(w.formatting_inference_failures+" formatting translations failed");return parts.join("\n");}
function render(){
  const container=$("jobs");
  container.replaceChildren();
  $("active-count").textContent=[...jobs.values()].filter(j=>!terminal.has(j.status)).length+" active";
  if(!jobs.size){ const blank=document.createElement("div");blank.className="empty";const symbol=document.createElement("span");symbol.className="file-symbol";symbol.textContent="▤";const heading=document.createElement("strong");heading.textContent="No translations yet";const p=document.createElement("p");p.textContent="Upload a document to start a job. Its progress and download will appear here.";blank.append(symbol,heading,p);container.append(blank);return;}
  for(const j of jobs.values()){
    const el=$("job-template").content.firstElementChild.cloneNode(true);
    const node=s=>el.querySelector(s);const p=j.progress||{};const percent=Math.max(0,Math.min(100,Number(p.overall_percent)||0));
    node(".filename").textContent=j.original_name||"Document";
    node(".meta").textContent=(languages[j.source_lang]||j.source_lang||"")+" → "+(languages[j.target_lang]||j.target_lang||"")+" · "+(models.find(m=>m.id===j.model_key)?.label||"Hy-MT3");
    if(j.document_type==="pdf")node(".meta").textContent+=" · "+(j.output_type==="docx"?"PDF → Word":"PDF (legacy output)");
    node(".status").textContent=statusNames[j.status]||j.status;node(".status").classList.add(j.status);
    node(".phase").textContent=j.cancel_requested?"Cancellation requested…":j.status==="pending"&&j.queue_position?"Queue position "+j.queue_position:terminal.has(j.status)?statusNames[j.status]:phases[p.phase]||"Processing";
    node(".percent").textContent=percent.toFixed(0)+"%";node(".fill").style.width=percent+"%";node(".track").setAttribute("aria-valuenow",String(percent));
    const details=[];if(p.total!=null)details.push(p.completed+" / "+p.total+" "+(p.unit||"item")+"s");if(j.cache)details.push(j.cache.hits+" cache hits");if(j.terminology_summary?.corrections)details.push(j.terminology_summary.corrections+" terminology corrections");if(j.poll_error)details.push("Connection lost — retrying");
    node(".detail").textContent=details.join(" · ");
    const warning=node(".warning");const warningMessage=j.error||warningText(j.warnings||{});if(warningMessage){warning.textContent=warningMessage;warning.hidden=false;}
    const download=node(".download");if(j.download){el.classList.add("ready");download.hidden=false;download.href=j.download.url;download.textContent="Download "+(j.download.filename.toLowerCase().endsWith(".pdf")?"PDF":"DOCX")+" ↓";download.setAttribute("download",j.download.filename);}
    const cancel=node(".cancel");if(!terminal.has(j.status)){cancel.hidden=false;cancel.disabled=Boolean(j.cancel_requested)||p.phase==="verifying";cancel.onclick=async()=>{cancel.disabled=true;try{jobs.set(j.job_id,await api("/api/jobs/"+j.job_id+"/cancel",{method:"POST"}));render();}catch(e){$("message").textContent=e.message;cancel.disabled=false;}};}
    const dismiss=node(".dismiss");if(terminal.has(j.status)){dismiss.hidden=false;dismiss.onclick=()=>{jobs.delete(j.job_id);storageWrite();render();};}
    container.append(el);
  }
}
let polling=false;
async function poll(){if(polling)return;polling=true;try{await Promise.all([...jobs.entries()].filter(([,j])=>!terminal.has(j.status)).map(async([id,j])=>{try{const data=await api("/api/jobs/"+id);if(jobs.has(id))jobs.set(id,data);}catch(e){if(!jobs.has(id))return;if(e.status===404){jobs.delete(id);storageWrite();}else jobs.set(id,{...j,poll_error:true});}}));render();}finally{polling=false;}}
$("file").addEventListener("change",e=>setFile(e.target.files[0]));
for(const event of ["dragenter","dragover"]){$("dropzone").addEventListener(event,e=>{e.preventDefault();$("dropzone").classList.add("drag");});}
for(const event of ["dragleave","drop"]){$("dropzone").addEventListener(event,e=>{e.preventDefault();$("dropzone").classList.remove("drag");});}
$("dropzone").addEventListener("drop",e=>setFile(e.dataTransfer.files[0]));
$("model").addEventListener("change",modelNote);
$("upload-form").addEventListener("submit",async e=>{
  e.preventDefault();$("message").textContent="";
  if(!selectedFile||!(/\.(docx|pdf)$/i.test(selectedFile.name))){$("message").textContent="Choose a .docx or .pdf document.";return;}
  if(selectedFile.size>25*1024*1024){$("message").textContent="This document exceeds the 25 MiB limit.";return;}
  if($("source").value===$("target").value){$("message").textContent="Choose two different languages.";return;}
  const form=new FormData();form.append("file",selectedFile);form.append("source_lang",$("source").value);form.append("target_lang",$("target").value);form.append("model_key",$("model").value);
  $("submit").disabled=true;$("submit").textContent="Uploading…";
  try{const j=await api("/api/jobs",{method:"POST",body:form});const existing=[...jobs.entries()];jobs.clear();jobs.set(j.job_id,j);for(const [id,value] of existing)jobs.set(id,value);storageWrite();setFile(null);$("file").value="";render();}
  catch(error){$("message").textContent=error.message;}
  finally{$("submit").disabled=false;$("submit").textContent="Translate document →";}
});
async function init(){
  try{const cfg=await api("/api/models");languages=cfg.languages;models=cfg.models;
    for(const [code,name] of Object.entries(languages)){$("source").append(option(code,name));$("target").append(option(code,name));}
    $("source").value="en";$("target").value="vi";
    for(const m of models)$("model").append(option(m.id,m.label));$("model").value=cfg.default;
    for(const id of storageRead()){if(typeof id==="string"&&/^[0-9a-f]{32}$/.test(id)){try{jobs.set(id,await api("/api/jobs/"+id));}catch{}}}
    storageWrite();render();await ping();setInterval(poll,1000);setInterval(ping,15000);
  }catch(e){$("message").textContent="Could not load app configuration. Refresh the page."; $("submit").disabled=true;}
}
init();
