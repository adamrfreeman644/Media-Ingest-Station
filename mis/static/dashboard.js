const byId = id => document.getElementById(id);
const element = (tag, text) => Object.assign(document.createElement(tag), {textContent: text});
let reviewKey = "";

async function request(url, options) {
    const reply = await fetch(url, options);
    const data = await reply.json();
    if (!reply.ok) throw Error(typeof data.detail === "string" ? data.detail : "Request failed");
    return data;
}

function showFeed(id, value) {
    const frame = byId(id);
    if (value && frame.getAttribute("src") !== value) frame.setAttribute("src", value);
    frame.hidden = !value;
    byId(id + "-empty").hidden = !!value;
}

function driveTile(data) {
    const tile = element("article", "");
    tile.className = "bay";
    const job = data.active_job;
    const title = job?.title || job?.requested_title || job?.request?.title;
    const state = job?.current_operation || job?.state || data.media?.status_message ||
        (data.exists ? "Ready" : "Drive disconnected");
    tile.append(element("strong", title ? data.name + " · " + title : data.name), element("span", state));
    if (job) {
        const progress = element("progress", "");
        progress.max = 100;
        progress.value = job.progress || 0;
        const disc = job.disc ? "Disc " + job.disc + " · " : "";
        tile.append(progress, element("span", disc + Math.round(progress.value) + "%"));
    }
    return tile;
}

async function openReview(item) {
    const panel = byId("review-form");
    panel.replaceChildren(element("p", "Loading staged tracks…"));
    try {
        const data = await request("/api/review/" + item.id);
        const form = element("form", "");
        form.append(element("h3", data.title), element("p", data.detail));
        const inputs = data.tracks.map(track => {
            const category = element("select", "");
            const name = element("input", "");
            const episode = element("input", "");
            const label = element("label", track);
            name.placeholder = "Title, or Main for the main feature";
            episode.type = "number";
            episode.min = 1;
            episode.max = 999;
            episode.placeholder = "Episode number";
            episode.hidden = true;
            for (const option of ["Skip", "episode", "feature", "extras", "behind the scenes",
                "deleted scenes", "interviews", "featurettes", "trailers"])
                category.append(new Option(option, option));
            category.onchange = () => { episode.hidden = category.value !== "episode"; };
            label.append(category, name, episode);
            form.append(label);
            return {track, category, name, episode};
        });
        const save = element("button", "Import selected tracks");
        save.type = "submit";
        form.append(save);
        form.onsubmit = async event => {
            event.preventDefault();
            save.disabled = true;
            try {
                const assignments = inputs.filter(row => row.category.value !== "Skip").map(row => ({
                    track: row.track, name: row.name.value.trim(), category: row.category.value,
                    episode: row.episode.value ? Number(row.episode.value) : null
                }));
                const reply = await request("/api/review/" + item.id, {
                    method: "POST", headers: {"Content-Type": "application/json"},
                    body: JSON.stringify(assignments)
                });
                panel.replaceChildren(element("p", `Imported ${reply.imported} track(s). ${reply.remaining} still need review.`));
            } catch (error) {
                panel.prepend(element("p", error.message));
            } finally { save.disabled = false; }
        };
        panel.replaceChildren(form);
    } catch (error) { panel.replaceChildren(element("p", error.message)); }
}

async function refresh() {
    try {
        const data = await request("/api/status");
        showFeed("kiosk", data.kiosk);
        showFeed("camera", data.camera);
        byId("status").textContent = data.error || (data.armed ? "Armed · " + data.armed : "Scan a box to arm the drives.");
        byId("drives").replaceChildren(...(data.drives.length ? data.drives.map(driveTile) :
            [element("p", "No optical drives detected.")]));
        byId("recent").textContent = data.recent.length ? "Last imported · " + data.recent[0].title : "";
        const key = data.reviews.map(item => item.id).join(",");
        if (key !== reviewKey) {
            reviewKey = key;
            byId("reviews").hidden = !key;
            byId("review-list").replaceChildren(...data.reviews.map(item => {
                const button = element("button", item.title + " · disc " + item.disc);
                button.onclick = () => openReview(item);
                return button;
            }));
        }
    } catch (error) {
        byId("status").textContent = "Dashboard connection interrupted: " + error.message;
    } finally {
        setTimeout(refresh, 2500);
    }
}
refresh();
