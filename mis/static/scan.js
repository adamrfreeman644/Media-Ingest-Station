const form = document.querySelector("#scan");
const field = name => form.elements.namedItem(name);
const byId = id => document.getElementById(id);
const message = byId("message");
let photos;
let candidates = [];

async function request(url, options) {
    const response = await fetch(url, options);
    const body = await response.json();
    if (!response.ok) throw Error(typeof body.detail === "string" ? body.detail : "Check the form.");
    return body;
}

async function perform(button, callback) {
    button.disabled = true;
    message.textContent = "";
    try { await callback(); }
    catch (error) { message.textContent = error.message; }
    finally { button.disabled = false; }
}

function showFields() {
    const type = field("media_type").value;
    byId("creator").hidden = !["music", "audiobook"].includes(type);
    byId("season").hidden = type !== "tv";
    byId("runtime").hidden = type !== "movie";
}
field("media_type").addEventListener("change", showFields);

async function lookup() {
    if (!field("barcode").reportValidity()) return;
    candidates = await request("/api/barcode/" + field("barcode").value);
    const placeholder = new Option("Choose a result or type a title", "");
    byId("candidates").replaceChildren(placeholder, ...candidates.map((item, index) =>
        new Option(item.title + " · " + item.source, String(index))));
    byId("matches").hidden = !candidates.length;
    if (!candidates.length) message.textContent = "No lookup match. Read the box photos or enter the title.";
}

byId("lookup").onclick = event => perform(event.target, lookup);
byId("candidates").onchange = event => {
    const item = candidates[event.target.value];
    if (!item) return;
    field("title").value = item.title;
    if (item.media_type) field("media_type").value = item.media_type;
    if (item.creator) field("creator").value = item.creator;
    showFields();
};

byId("scan-camera").onclick = event => perform(event.target, async () => {
    if (!window.BarcodeDetector || !navigator.mediaDevices?.getUserMedia) {
        field("barcode").focus();
        throw Error("Camera scanning needs HTTPS and a supported browser. You can enter the barcode.");
    }
    const supported = await BarcodeDetector.getSupportedFormats();
    const formats = ["ean_13", "ean_8", "upc_a", "upc_e"].filter(type => supported.includes(type));
    if (!formats.length) throw Error("This browser does not support retail barcode scanning.");
    const detector = new BarcodeDetector({formats});
    const stream = await navigator.mediaDevices.getUserMedia({video: {facingMode: {ideal: "environment"}}});
    const video = byId("preview");
    video.srcObject = stream;
    video.hidden = false;
    try {
        await video.play();
        for (let frame = 0; frame < 100; frame++) {
            const results = await detector.detect(video);
            const result = results.find(item => /^\d{6,14}$/.test(item.rawValue));
            if (result) {
                field("barcode").value = result.rawValue;
                await lookup();
                return;
            }
            await new Promise(resolve => setTimeout(resolve, 180));
        }
        throw Error("No barcode detected. Try again or enter the numbers.");
    } finally {
        stream.getTracks().forEach(track => track.stop());
        video.hidden = true;
    }
});

for (const side of ["front", "back"])
    field(side).addEventListener("change", () => { photos = undefined; });

async function uploadPhotos() {
    const data = new FormData();
    for (const side of ["front", "back"]) {
        if (!field(side).reportValidity()) throw Error("Take both box photos.");
        data.append(side, field(side).files[0]);
    }
    const result = await request("/api/photos", {method: "POST", body: data});
    photos = result.id;
    const lines = Object.values(result.text).filter(Boolean);
    byId("ocr").textContent = lines.join("\n\n");
    byId("evidence").hidden = !lines.length;
    const runtime = lines.join(" ").match(/(?:running time|runtime)\D{0,10}(\d{2,3})\s*(?:min|mins)/i);
    if (runtime && !field("runtime").value) field("runtime").value = runtime[1];
    message.textContent = "Photos saved. Confirm the title and disc details.";
}
byId("read-box").onclick = event => perform(event.target, uploadPhotos);

form.onsubmit = event => {
    event.preventDefault();
    perform(event.submitter, async () => {
        if (!photos) await uploadPhotos();
        const body = {photos};
        for (const key of ["barcode", "title", "creator", "media_type"]) body[key] = field(key).value.trim();
        for (const key of ["year", "season", "runtime", "first_disc", "disc_count"]) {
            const value = field(key).value;
            if (value) body[key] = Number(value);
        }
        const reply = await request("/api/release", {
            method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)
        });
        message.textContent = reply.armed ? "Ready. Insert the next disc." : "Physical release catalogued.";
    });
};

byId("disarm").onclick = event => perform(event.target, async () => {
    await request("/api/disarm", {method: "POST"});
    message.textContent = "Drives disarmed. Current rips continue.";
});
