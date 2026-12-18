const form = document.querySelector("#scan");
const field = name => form.elements.namedItem(name);
const byId = id => document.getElementById(id);
const message = byId("message");
let photos;
let candidates = [];
let revision = 0;
let previewRequest = 0;
let previewTimer;
let saving = false;
let selectedDrive;
const types = {movie: "Movie", tv: "TV", music: "Music CD", audiobook: "Audiobook CD", other: "Other"};

function openGoogle(title) {
    const query = title.trim();
    if (!query) {
        field("title").focus();
        message.textContent = "Enter a title first.";
        return;
    }
    const url = new URL("https://www.google.com/search");
    url.searchParams.set("q", query);
    window.open(url.href, "_blank", "noopener,noreferrer");
}
byId("google-title").onclick = () => openGoogle(field("title").value);

function setIntakeDrive(drive, action) {
    if (saving) return;
    selectedDrive = {slot: drive.name, port: drive.control_port, action, pending: drive.pending?.id};
    if (action === "edit") {
        const entry = drive.pending;
        revision++;
        photos = entry.photos || undefined;
        field("manual").checked = !!entry.manual;
        for (const key of ["front", "back"]) field(key).value = "";
        for (const key of ["barcode", "title", "media_type", "creator", "narrator", "year",
                           "season", "runtime", "first_disc", "disc_count"]) field(key).value = entry[key] ?? "";
        byId("matches").hidden = true;
        byId("evidence").hidden = true;
    }
    showFields();
    field(field("title").value ? "title" : "barcode").focus();
}
window.addEventListener("scan-drive-intake", event => setIntakeDrive(event.detail.drive, event.detail.action));
byId("cancel-drive-selection").onclick = () => { selectedDrive = undefined; showFields(); };


function fieldsPayload() {
    const type = field("media_type").value;
    const body = {media_type: type, manual: field("manual").checked};
    const barcode = normalizedBarcode();
    if (barcode) body.barcode = barcode;
    body.title = field("title").value.trim();
    if (["music", "audiobook"].includes(type)) body.creator = field("creator").value.trim();
    if (type === "audiobook") body.narrator = field("narrator").value.trim();
    for (const key of ["year", "season", "runtime", "first_disc", "disc_count"]) {
        const input = field(key);
        if (!input.disabled && input.value) body[key] = Number(input.value);
    }
    return body;
}

function updatePreview() {
    const current = ++previewRequest;
    const stage = byId("staging-path"), library = byId("library-path");
    clearTimeout(previewTimer);
    library.textContent = "";
    const body = fieldsPayload();
    if (body.media_type === "other") {
        stage.textContent = "Catalogue only; no files will be ripped.";
        return;
    }
    if (!body.title || (body.media_type === "tv" && body.season == null) ||
        (["music", "audiobook"].includes(body.media_type) && !body.creator)) {
        stage.textContent = "Enter the release details to preview.";
        return;
    }
    stage.textContent = "Checking output path…";
    previewTimer = setTimeout(async () => {
        try {
            const reply = await request("/api/release/preview", {
                method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)
            });
            if (current !== previewRequest) return;
            stage.textContent = reply.staging || "";
            library.textContent = reply.library ? "Library folder: " + reply.library : "";
        } catch (error) {
            if (current === previewRequest) stage.textContent = error.message;
        }
    }, 250);
}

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
    const audio = ["music", "audiobook"].includes(type);
    field("creator").required = audio;
    field("season").required = type === "tv";
    byId("title-label").textContent = {movie: "Movie title", tv: "Series title", music: "Album title",
                                     audiobook: "Book title", other: "Title"}[type];
    byId("creator-label").textContent = type === "audiobook" ? "Author" : "Album artist";
    byId("first-disc-label").textContent = type === "movie" ? "Movie disc (leave blank for a single disc)" :
                                                     audio ? "Starting audio disc" : "Starting disc";
    for (const [label, key, visible] of [
        ["creator", "creator", audio], ["narrator", "narrator", type === "audiobook"],
        ["season", "season", type === "tv"], ["runtime", "runtime", type === "movie"],
        ["first-disc", "first_disc", type !== "other"]
    ]) {
        byId(label).hidden = !visible;
        field(key).disabled = !visible;
    }
    field("barcode").required = !field("manual").checked;
    for (const key of ["front", "back"]) field(key).required = !field("manual").checked && !photos;
    const selection = selectedDrive && ({start: "Start rip", wait: "Wait for disc", edit: "Save waiting details"})[selectedDrive.action];
    byId("drive-selection").textContent = selection ? `Drive ${selectedDrive.slot}: ${selection}` : "";
    byId("cancel-drive-selection").hidden = !selection;
    byId("submit-release").textContent = type === "other" ? "Save to catalogue" : selection || "Save release and arm drives";
    updatePreview();
}
for (const name of ["media_type", "manual"]) field(name).addEventListener("change", showFields);
form.addEventListener("input", updatePreview);
field("barcode").addEventListener("keydown", event => {
    if (event.key === "Enter") {
        event.preventDefault();
        byId("lookup").click();
    }
});
form.addEventListener("reset", event => {
    if (saving) { event.preventDefault(); return; }
    revision++;
    photos = undefined;
    candidates = [];
    selectedDrive = undefined;
    byId("candidate-details").replaceChildren();
    byId("matches").hidden = true;
    byId("ocr").textContent = "";
    byId("evidence").hidden = true;
    byId("evidence").open = false;
    message.textContent = "";
    setTimeout(() => { showFields(); field("barcode").focus(); }, 0);
});

function normalizedBarcode() {
    return field("barcode").value.trim().replace(/[\s-]/g, "").toUpperCase();
}

async function lookup() {
    const code = normalizedBarcode();
    if (!/^(?:[0-9]{6,14}|[0-9]{9}X)$/.test(code)) throw Error("Enter a retail barcode or an ISBN.");
    const started = revision;
    const result = await request("/api/barcode/" + code);
    if (started !== revision || normalizedBarcode() !== code) return;
    candidates = result;
    byId("candidate-details").replaceChildren(...candidates.map(item => {
        const row = document.createElement("li");
        const title = document.createElement("strong");
        title.textContent = item.title;
        const detail = document.createElement("span");
        const badge = document.createElement("strong");
        badge.className = "scan-type-badge";
        badge.textContent = types[item.media_type] || "Type not identified";
        detail.textContent = [item.release_date || item.year,
                              item.season != null ? "Season " + item.season : "", item.creator,
                              item.source, item.confidence != null ? item.confidence + "%" : ""]
                              .filter(Boolean).join(" · ");
        const select = document.createElement("button");
        select.type = "button";
        select.textContent = "Use this match";
        select.onclick = () => useCandidate(item);
        const google = document.createElement("button");
        google.type = "button";
        google.textContent = "Google this";
        google.onclick = () => openGoogle([item.title, item.year].filter(Boolean).join(" "));
        row.append(title, document.createElement("br"), detail, document.createElement("br"), badge, select, google);
        return row;
    }));
    byId("matches").hidden = !candidates.length;
    if (!candidates.length) message.textContent = "No lookup match. Read the box photos or enter the title manually.";
}

byId("lookup").onclick = event => perform(event.target, lookup);
function useCandidate(item) {
    field("title").value = item.title;
    if (item.media_type) field("media_type").value = item.media_type;
    for (const key of ["creator", "year", "season", "narrator", "runtime", "first_disc", "disc_count"])
        if (Object.prototype.hasOwnProperty.call(item, key)) field(key).value = item[key] ?? "";
    showFields();
    field("title").focus();
}
byId("candidate-manual").onclick = () => {
    field("manual").checked = true;
    byId("matches").hidden = true;
    showFields();
    field("title").focus();
};

byId("scan-camera").onclick = event => perform(event.target, async () => {
    const started = revision;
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
            if (started !== revision) return;
            const results = await detector.detect(video);
            if (started !== revision) return;
            const result = results.find(item => /^\d{6,14}$/.test(item.rawValue));
            if (result) {
                field("barcode").value = result.rawValue;
                message.textContent = "Barcode captured. Choose Look up barcode to search providers.";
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
    field(side).addEventListener("change", () => {
        revision++;
        photos = undefined;
        byId("ocr").textContent = "";
        byId("evidence").hidden = true;
        showFields();
    });

async function uploadPhotos() {
    const started = revision;
    const data = new FormData();
    for (const side of ["front", "back"]) {
        if (!field(side).files.length) throw Error("Take both box photos.");
        data.append(side, field(side).files[0]);
    }
    const result = await request("/api/photos", {method: "POST", body: data});
    if (started !== revision) return;
    photos = result.id;
    const lines = Object.values(result.text).filter(Boolean);
    byId("ocr").textContent = lines.join("\n\n");
    byId("evidence").hidden = !lines.length;
    const runtime = lines.join(" ").match(/(?:running time|runtime)\D{0,10}(\d{2,3})\s*(?:min|mins)/i);
    if (runtime && !field("runtime").value) field("runtime").value = runtime[1];
    updatePreview();
    showFields();
    message.textContent = "Photos saved. Confirm the title and disc details.";
}
byId("read-box").onclick = event => perform(event.target, uploadPhotos);

form.onsubmit = event => {
    event.preventDefault();
    if (saving) return;
    perform(event.submitter || byId("submit-release"), async () => {
        saving = true;
        byId("clear-scan").disabled = true;
        try {
            const withPhoto = ["front", "back"].some(side => field(side).files.length);
            if (!photos && (!field("manual").checked || withPhoto)) {
                await uploadPhotos();
                if (!photos) throw Error("Box photos changed. Review the release and try again.");
            }
            const body = fieldsPayload();
            if (photos) body.photos = photos;
            if (selectedDrive && body.media_type !== "other") {
                Object.assign(body, {drive_slot: selectedDrive.slot, drive_port: selectedDrive.port,
                    drive_action: selectedDrive.action, pending_id: selectedDrive.pending});
            }
            const reply = await request("/api/release", {
                method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)
            });
            const slot = selectedDrive?.slot;
            message.textContent = reply.started ? `Rip started on drive ${slot}.` :
                reply.armed ? (slot ? `Drive ${slot} is waiting for the next disc.` : "Ready. Insert the next disc.") :
                "Physical release catalogued.";
            selectedDrive = undefined;
            showFields();
            window.dispatchEvent(new Event("scan-drive-refresh"));
        } finally {
            saving = false;
            byId("clear-scan").disabled = false;
        }
    });
};

byId("disarm").onclick = event => perform(event.target, async () => {
    await request("/api/disarm", {method: "POST"});
    message.textContent = "All-drive queue disarmed. Individual waiting requests and current rips continue.";
    window.dispatchEvent(new Event("scan-drive-refresh"));
});

showFields();
