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
    const count = document.getElementById("device-count");
    const refresh = document.getElementById("refresh-devices");

    async function loadDevices() {
        if (refreshing) return;
        refreshing = true;
        refresh.disabled = true;
        try {
            const data = await requestJSON(devicesContainer.dataset.url);
            server.textContent = "Connected";
            count.textContent = data.devices.filter(device => device.online).length;
            const list = element("ul", undefined, "records");
            for (const device of data.devices) {
                const row = element("li");
                const name = element("div");
                name.append(element("strong", device.machine_id));
                name.append(element("small", `Last heartbeat · ${localDate(device.last_seen)}`, "identifier"));
                const label = device.role === "controller" ? "Main ESP32" : "ESP32-CAM";
                row.append(name, element("span", label));
                if (device.role === "camera") {
                    row.append(element("span", device.camera_ready ? "Hardware ready" : "Hardware unavailable"));
                }
                row.append(element("span", device.online ? "Online" : "Offline",
                    `badge ${device.online ? "online" : "offline"}`));
                list.append(row);
            }
            devicesContainer.replaceChildren(data.devices.length ? list : element("p", "No device heartbeat received."));
        } catch {
            server.textContent = "Unavailable";
            count.textContent = "—";
            devicesContainer.replaceChildren(element("p", "Device status is temporarily unavailable.", "error"));
        } finally {
            refresh.disabled = false;
            refreshing = false;
        }
    }

    refresh.addEventListener("click", loadDevices);
    loadDevices();
    setInterval(loadDevices, 5000);
}
