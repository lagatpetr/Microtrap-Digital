"use strict";

const workspace = document.getElementById("camera-workspace");

if (workspace) {
    const machine = document.getElementById("machine");
    const sample = document.getElementById("sample");
    const connection = document.getElementById("connection");
    const hardware = document.getElementById("hardware-status");
    const flash = document.getElementById("flash-status");
    const feedback = document.getElementById("command-feedback");
    const preview = document.getElementById("preview-image");
    const empty = document.getElementById("preview-message");
    const previewTime = document.getElementById("preview-time");
    const fullscreen = document.getElementById("fullscreen");
    const commands = document.getElementById("commands");
    const gallery = document.getElementById("gallery");
    const buttons = [...workspace.querySelectorAll("button[data-action]")];
    const pumpButtons = [...workspace.querySelectorAll("button[data-controller]")];
    const pumpStarts = [1, 2].map(number => ({
        number,
        button: document.getElementById(`start-pump-${number}`),
        status: document.getElementById(`pump-${number}-status`),
    }));
    const pumpConnection = document.getElementById("controller-connection");
    const pumpState = document.getElementById("controller-state");
    const pumpPairHelp = document.getElementById("controller-pair-help");
    const pumpFeedback = document.getElementById("controller-feedback");

    let state = null;
    let sending = false;
    let controllerSending = false;
    let generation = 0;
    let polling = false;
    let requestedSample = workspace.dataset.sample;
    let frameURL = "";
    let frameDate = "";
    let frameTimeout;
    let sampleKey = "";
    let galleryKey = "";

    function apiPath() {
        return `/api/cameras/${encodeURIComponent(machine.value)}`;
    }

    function clearPreview(message) {
        clearTimeout(frameTimeout);
        if (frameURL) URL.revokeObjectURL(frameURL);
        frameURL = "";
        frameDate = "";
        preview.removeAttribute("src");
        preview.hidden = true;
        empty.textContent = message;
        empty.hidden = false;
        previewTime.textContent = "No current frame";
        fullscreen.hidden = true;
    }

    function setButtons() {
        const device = state?.device;
        const busy = sending || state?.commands.some(command => command.status === "pending");
        for (const button of buttons) {
            const action = button.dataset.action;
            const needsCamera = action === "capture" || action === "start_preview";
            button.disabled = busy || !device?.online || !device.remote_control
                || (needsCamera && !device.camera_ready)
                || (action === "start_preview" && device.preview_running)
                || (action === "stop_preview" && !device.preview_running);
        }
        const controller = state?.controller;
        const ready = Boolean(controller?.online) && !controllerSending;
        const canStart = ready && !controller.running_pump && controller.command_status !== "pending";
        for (const pump of pumpStarts) {
            pump.button.disabled = !canStart;
        }
        for (const button of pumpButtons) {
            button.disabled = !ready;
        }
    }

    function renderStatus(data) {
        const device = data.device;
        const online = Boolean(device?.online);
        connection.textContent = device ? (online ? "Online" : "Offline") : "Awaiting heartbeat";
        connection.className = `badge ${online ? "online" : "offline"}`;
        hardware.textContent = !device ? "Power on the assigned camera." : [
            device.camera_ready ? "Camera hardware ready" : "Camera hardware unavailable",
            `Last heartbeat ${localDate(device.last_seen)}`,
            device.remote_control ? "" : "Firmware update required for remote controls",
        ].filter(Boolean).join(" · ");
        flash.textContent = online && device.remote_control ? (device.flashlight ? "On" : "Off") : "Unknown";
        const controller = data.controller;
        const controllerOnline = controller?.online || data.controller_device?.online;
        pumpConnection.textContent = controllerOnline ? "Online" : "Offline";
        pumpConnection.className = `badge ${controllerOnline ? "online" : "offline"}`;
        pumpPairHelp.hidden = !controllerOnline || Boolean(controller?.online);
        for (const pump of pumpStarts) {
            const active = controller?.online && controller.running_pump === pump.number;
            const starting = controller?.online && controller.command_status === "pending"
                && controller.action === `start_${pump.number}`;
            const status = !controller?.online ? "Unknown" : active ? "Running" : starting ? "Starting" : "Off";
            if (pump.status.textContent !== status) pump.status.textContent = status;
            pump.status.className = `badge${active ? " online" : starting ? " pending" : ""}`;
        }
        pumpState.textContent = !controller?.online ? (controllerOnline ? "Connected · keypad control" : "") : [
            controller.sample_id ? `Keypad sample ${controller.sample_id}` : "",
            controller.command_status ? `Last command ${controller.command_status}` : "",
        ].filter(Boolean).join(" · ");
    }

    function updateLists(data) {
        const newSampleKey = JSON.stringify(data.samples);
        if (newSampleKey !== sampleKey) {
            const previous = requestedSample || sample.value;
            sample.replaceChildren(new Option("No sample", ""), ...data.samples.map(item =>
                new Option(`${item.title || "Untitled draft"} · ${item.id}`, item.id)));
            if (data.samples.some(item => item.id === previous)) sample.value = previous;
            requestedSample = "";
            sampleKey = newSampleKey;
        }

        const rows = data.commands.map(command => {
            const row = element("li");
            const details = element("div");
            details.append(element("strong", command.action));
            if (command.message) details.append(element("small", command.message, "identifier"));
            row.append(details, element("span", command.status, `badge ${command.status}`),
                element("time", localDate(command.created_at)));
            return row;
        });
        commands.replaceChildren(...(rows.length ? rows : [element("li", "No commands sent.")]));

        const newGalleryKey = JSON.stringify(data.photos);
        if (newGalleryKey !== galleryKey) {
            const photos = data.photos.map(photo => {
                const figure = element("figure");
                const viewer = element("a");
                viewer.href = `/photographs/${photo.id}`;
                viewer.target = "_blank";
                viewer.rel = "noopener";
                const image = element("img");
                image.src = viewer.href;
                image.alt = "Original camera photograph";
                image.loading = "lazy";
                viewer.append(image);
                const caption = element("figcaption", `${localDate(photo.received_at)} · ${photo.width} × ${photo.height} px`);
                caption.append(element("small", photo.sample_id || "No sample", "identifier"));
                const download = element("a", "Download JPEG");
                download.href = `${viewer.href}?download=1`;
                const analysis = element("a", {
                    queued: "Analysis queued",
                    processing: "Analyzing capture",
                    completed: "View analysis",
                    failed: "Analysis failed",
                }[photo.analysis_status] || "Analysis");
                analysis.href = `/analysis/${photo.id}`;
                caption.append(download, document.createTextNode(" · "), analysis);
                if (photo.lab_status) {
                    const report = element("a", {
                        queued: "Lab report queued",
                        processing: "Preparing lab report",
                        completed: "View lab report",
                        failed: "Lab report unavailable",
                    }[photo.lab_status]);
                    report.href = `/captures/${photo.id}/lab-report`;
                    caption.append(document.createTextNode(" · "), report);
                }
                figure.append(viewer, caption);
                return figure;
            });
            gallery.replaceChildren(...(photos.length ? photos : [element("p", "No photographs captured.")]));
            galleryKey = newGalleryKey;
        }
    }

    async function updatePreview(data, version) {
        if (!data.preview_at) {
            const message = data.device?.preview_running && data.device.online
                ? "Waiting for a current camera frame…" : "Start preview to see the camera image.";
            clearPreview(message);
            return;
        }
        if (data.preview_at === frameDate) return;
        const deadline = performance.now() + data.preview_ttl_ms;
        try {
            const response = await fetch(`${apiPath()}/preview?t=${encodeURIComponent(data.preview_at)}`, {
                cache: "no-store", signal: AbortSignal.timeout(5000),
            });
            if (!response.ok) throw new Error("Frame unavailable");
            const nextURL = URL.createObjectURL(await response.blob());
            const candidate = new Image();
            candidate.src = nextURL;
            try {
                await candidate.decode();
            } catch (error) {
                URL.revokeObjectURL(nextURL);
                throw error;
            }
            if (version !== generation || performance.now() >= deadline) {
                URL.revokeObjectURL(nextURL);
                return;
            }
            if (frameURL) URL.revokeObjectURL(frameURL);
            clearTimeout(frameTimeout);
            frameURL = nextURL;
            frameDate = data.preview_at;
            preview.src = frameURL;
            preview.hidden = false;
            empty.hidden = true;
            fullscreen.hidden = !document.fullscreenEnabled;
            previewTime.textContent = `Frame received ${localDate(frameDate)}`;
            frameTimeout = setTimeout(() => clearPreview("Waiting for a current camera frame…"),
                Math.max(0, deadline - performance.now()));
        } catch {
            if (version === generation) clearPreview("Waiting for a current camera frame…");
        }
    }

    async function poll() {
        if (polling || sending) return;
        polling = true;
        const version = generation;
        try {
            const data = await requestJSON(`${apiPath()}/state`);
            if (version !== generation) return;
            state = data;
            renderStatus(data);
            updateLists(data);
            setButtons();
            await updatePreview(data, version);
        } catch (error) {
            if (version !== generation) return;
            state = null;
            setButtons();
            renderStatus({});
            clearPreview("Camera status unavailable.");
            connection.textContent = "Unavailable";
            connection.className = "badge offline";
            hardware.textContent = error.message;
            flash.textContent = "Unknown";
        } finally {
            polling = false;
            if (version !== generation) poll();
        }
    }

    for (const button of buttons) {
        button.addEventListener("click", async () => {
            const version = generation;
            const action = button.dataset.action;
            sending = true;
            setButtons();
            feedback.textContent = "Sending command…";
            try {
                await requestJSON(`${apiPath()}/commands`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json", "X-CSRF-Token": workspace.dataset.csrf },
                    body: JSON.stringify({ action, sample_id: action === "capture" ? sample.value : null }),
                });
                if (version === generation) {
                    feedback.textContent = "Command queued. Check camera responses for its status.";
                    state = null;
                }
            } catch (error) {
                if (version === generation) feedback.textContent = error.message;
            } finally {
                sending = false;
                setButtons();
                poll();
            }
        });
    }

    async function sendControllerCommand(path, payload, confirmation) {
        if (controllerSending) return;
        const version = generation;
        controllerSending = true;
        setButtons();
        try {
            await requestJSON(`/api/controllers/${encodeURIComponent(machine.value)}${path}`, {
                method: "POST",
                headers: {"Content-Type": "application/json", "X-CSRF-Token": workspace.dataset.csrf},
                body: JSON.stringify(payload),
            });
            if (version === generation) pumpFeedback.textContent = confirmation;
        } catch (error) {
            if (version === generation) pumpFeedback.textContent = error.message;
        } finally {
            controllerSending = false;
            setButtons();
            poll();
        }
    }

    for (const pump of pumpStarts) {
        pump.button.addEventListener("click", () => {
            sendControllerCommand(`/pumps/${pump.number}/start`, {}, `Start pump ${pump.number} sent.`);
        });
    }

    for (const button of pumpButtons) {
        button.addEventListener("click", () => {
            const action = button.dataset.controller;
            sendControllerCommand("/commands", {action, sample_id: action === "set_sample" ? sample.value : null},
                action === "set_sample" ? "Keypad sample updated." : "Stop pumps sent.");
        });
    }

    machine.addEventListener("change", () => {
        generation += 1;
        state = null;
        sampleKey = "";
        galleryKey = "";
        sample.replaceChildren(new Option("No sample", ""));
        commands.replaceChildren(element("li", "Checking camera responses…"));
        gallery.replaceChildren(element("p", "Checking for evidence photographs…"));
        feedback.textContent = "";
        pumpFeedback.textContent = "";
        renderStatus({ device: null });
        clearPreview("Checking camera status…");
        setButtons();
        poll();
    });

    fullscreen.addEventListener("click", async () => {
        try {
            await document.getElementById("viewfinder").requestFullscreen();
        } catch {
            feedback.textContent = "Fullscreen is unavailable in this browser.";
        }
    });
    poll();
    setInterval(poll, 2000);
}
