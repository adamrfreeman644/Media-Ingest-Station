(() => {
    const list = document.getElementById("drive-status");
    const note = document.getElementById("drive-status-note");
    const pending = document.getElementById("drive-pending");
    let running = false;
    let changing = false;
    function button(name, callback) {
        const item = document.createElement("button");
        item.type = "button";
        item.textContent = name;
        item.onclick = callback;
        return item;
    }
    function intake(drive, action) {
        window.dispatchEvent(new CustomEvent("scan-drive-intake", {detail: {drive, action}}));
    }
    async function change(drive, action, confirmText) {
        if (changing || (confirmText && !window.confirm(confirmText))) return;
        changing = true;
        try {
            const reply = await fetch("/api/drives/" + encodeURIComponent(drive.name) + "/control", {
                method: "POST", headers: {"Content-Type": "application/json"},
                body: JSON.stringify({port: drive.control_port, action,
                    pending_id: drive.pending?.id, job_id: drive.active_job?.id})
            });
            if (!reply.ok) {
                const body = await reply.json();
                throw Error(typeof body.detail === "string" ? body.detail : "Drive action unavailable.");
            }
            await refresh();
        } catch (error) {
            document.getElementById("message").textContent = error.message;
        } finally { changing = false; }
    }
    async function refresh() {
        if (running || document.hidden) return;
        running = true;
        try {
            const reply = await fetch("/api/status", {cache: "no-store"});
            if (!reply.ok) throw Error("Drive status unavailable");
            const state = await reply.json();
            const drives = Array.isArray(state.drives) ? state.drives : [];
            list.replaceChildren(...drives.map(drive => {
                const media = drive.media || {}, job = drive.active_job;
                const item = document.createElement("li");
                const heading = document.createElement("strong");
                heading.textContent = drive.name || "Optical drive";
                item.append(heading, document.createTextNode(" · " + (media.label || drive.model || "Optical drive")));
                item.append(document.createElement("br"));
                item.append(document.createTextNode(drive.exists === false ? "Disconnected" :
                    media.status_message || drive.tray || media.tray || "Unknown status"));
                if (job) {
                    const bits = [job.title || job.media?.title, job.state, job.current_operation];
                    if (Number.isFinite(job.progress)) bits.push(Math.round(job.progress) + "%");
                    if (Number.isFinite(job.elapsed_seconds)) bits.push(Math.round(job.elapsed_seconds) + "s elapsed");
                    item.append(document.createElement("br"), document.createTextNode(bits.filter(Boolean).join(" · ")));
                }
                const tray = media.tray || drive.tray;
                const waiting = drive.pending;
                if (waiting) {
                    item.append(document.createElement("br"), document.createTextNode(
                        `Waiting: ${waiting.title} · Disc ${waiting.first_disc} (${waiting.disc_count} remaining)`));
                }
                if (drive.control_port) {
                    const controls = document.createElement("div");
                    controls.className = "buttons";
                    if (waiting) {
                        controls.append(button("Edit waiting details", () => intake(drive, "edit")));
                        controls.append(button("Stop waiting", () => change(drive, "stop-waiting")));
                    }
                    if (job) {
                        controls.append(button("Stop rip", () => change(drive, "cancel",
                            "Stop this rip on drive " + drive.name + "? Partial files will remain for review.")));
                    } else if (drive.exists) {
                        if (tray === "open" || tray === "empty") {
                            if (!waiting && !state.armed)
                                controls.append(button("Wait for disc", () => intake(drive, "wait")));
                            if (tray === "open") controls.append(button("Close tray", () => change(drive, "close")));
                            else controls.append(button("Open tray", () => change(drive, "open")));
                        } else if (tray === "disc" && media.present && !waiting && !state.armed) {
                            controls.append(button("Start rip", () => intake(drive, "start")));
                            controls.append(button("Eject", () => change(drive, "open", "Eject drive " + drive.name + "?")));
                        }
                    }
                    item.append(controls);
                }
                return item;
            }));
            const queued = state.pending;
            pending.textContent = queued ?
                `Waiting: ${queued.title}, disc ${queued.disc} (${queued.remaining} remaining). Not assigned to a specific drive.` :
                state.armed ? `Waiting: ${state.armed}. Not assigned to a specific drive.` : "No release waiting.";
            note.textContent = state.error || (!drives.length ? "No drives detected." : "");
        } catch {
            note.textContent = "Can’t refresh drive status. Shown results may be stale.";
        } finally {
            running = false;
        }
    }
    refresh();
    window.addEventListener("scan-drive-refresh", refresh);
    setInterval(refresh, 4000);
    document.addEventListener("visibilitychange", refresh);
})();
