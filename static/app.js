"use strict";

const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });

function localDate(value) {
    return value ? dateFormat.format(new Date(value)) : "—";
}

function element(tag, content, className) {
    const node = document.createElement(tag);
    if (content !== undefined) node.textContent = content;
    if (className) node.className = className;
    return node;
}

async function requestJSON(url, options = {}) {
    const response = await fetch(url, { cache: "no-store", signal: AbortSignal.timeout(6000), ...options });
    const payload = await response.json().catch(() => null);
    if (!response.ok || !payload) throw new Error(payload?.error || `Request failed (${response.status}).`);
    return payload;
}

for (const date of document.querySelectorAll("time[datetime]")) {
    date.textContent = localDate(date.dateTime);
}

const devicesContainer = document.getElementById("devices");
if (devicesContainer) {
    let refreshing = false;
    const server = document.getElementById("server-status");
    const count = document.getElementById("camera-count");
    const refresh = document.getElementById("refresh-devices");

    async function loadDevices() {
        if (refreshing) return;
        refreshing = true;
        refresh.disabled = true;
        try {
            const data = await requestJSON(devicesContainer.dataset.url);
            const cameras = data.devices.filter(device => device.role === "camera");
            server.textContent = "Connected";
            count.textContent = cameras.filter(device => device.online).length;
            const list = element("ul", undefined, "records");
            for (const camera of cameras) {
                const row = element("li");
                const name = element("div");
                name.append(element("strong", camera.machine_id));
                name.append(element("small", `Last heartbeat · ${localDate(camera.last_seen)}`, "identifier"));
                row.append(name, element("span", camera.camera_ready ? "Hardware ready" : "Hardware unavailable"));
                row.append(element("span", camera.online ? "Online" : "Offline",
                    `badge ${camera.online ? "online" : "offline"}`));
                list.append(row);
            }
            devicesContainer.replaceChildren(cameras.length ? list : element("p", "No camera heartbeat received."));
        } catch {
            server.textContent = "Unavailable";
            count.textContent = "—";
            devicesContainer.replaceChildren(element("p", "Camera status is temporarily unavailable.", "error"));
        } finally {
            refresh.disabled = false;
            refreshing = false;
        }
    }

    refresh.addEventListener("click", loadDevices);
    loadDevices();
    setInterval(loadDevices, 5000);
}
