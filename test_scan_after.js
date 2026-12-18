function assert(test,msg){if(!test)throw Error(msg);}
async function flush(){for(let i=0;i<15;i++)await Promise.resolve();}
(async()=>{
 await flush();
 assert(calls[0].url==="/api/status" && !calls[0].options.method,"view status only");
 assert(googles.length===0,"no unconditional Google");
 const initial=calls.length;
 els["scan-camera"].click();
 await flush();
 assert(fields.barcode.value==="11223344" && stoppedCamera && calls.length===initial,
     "camera capture fills the field but does not send an outbound lookup");
 const controls=els["drive-status"].children[0].children.at(-1);
 assert(controls.children.find(x=>x.textContent==="Wait for disc"),"wait visible on verified open drive");
 controls.children.find(x=>x.textContent==="Wait for disc").click();
 assert(els["drive-selection"].textContent.includes("A"),"wait selects drive A");
 assert(calls.every(x=>x.url!=="/api/release"),"selecting drive does not start");
 fields.barcode.value="12345678";
 let prevented=false;
 fields.barcode.events.keydown({key:"Enter",preventDefault(){prevented=true;}});
 await flush();
 assert(prevented && calls.at(-1).url==="/api/barcode/12345678","scanner Enter only looks up");
 const candidate=els["candidate-details"].children[0];
 assert(candidate.children[2].textContent.includes("2002-03-04") && candidate.children[2].textContent.includes("96%"),"candidate metadata");
 assert(!googles.length,"lookup did not contact Google");
 candidate.children.at(-1).click();
 assert(googles[0][0].endsWith("Hello%20%26%20Goodbye%3F%20%23%2B%202002"),"encoded candidate Google title");
 assert(googles[0][1]==="_blank" && googles[0][2]==="noopener,noreferrer","separate safe tab");
 candidate.children.at(-2).click();
 els["google-title"].click();
 assert(googles[1][0].endsWith("Hello%20%26%20Goodbye%3F%20%23%2B"),"Google editable title");
 els["candidate-manual"].click();
 assert(fields.manual.checked && !fields.front.required && !fields.barcode.required,"manual path clears requirements");
 assert(els.matches.hidden,"none-of-these dismisses candidates");
 fields.barcode.value="";
 formFixture.onsubmit({preventDefault(){},submitter:els["submit-release"]});
 await flush();
 const request=calls.find(x=>x.url==="/api/release");
 const body=JSON.parse(request.options.body);
 assert(body.drive_slot==="A" && body.drive_action==="wait" && body.narrator==="Reader","wait submits operator-selected drive and metadata");
 assert(!body.photos && !body.barcode && body.manual,"manual evidence omitted");
 formFixture.events.reset({preventDefault(){throw Error("busy");}});
 fields.manual.checked=false;fields.media_type.value="movie";fields.title.value="";
 timers.at(-1)();
 assert(fields.barcode.focused && fields.front.required && els["candidate-details"].children.length===0,"clear resets draft");
 print("Combined Scan UI smoke test: pass");
})().catch(e=>{print(e.stack || String(e));quit(1);});
