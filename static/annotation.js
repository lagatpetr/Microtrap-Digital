"use strict";

const annotations = document.getElementById("annotation-form");
if (annotations) {
    const saved = annotations.elements.annotations;
    const board = document.getElementById("annotation-board");
    const overlay = document.getElementById("overlay");
    const selection = document.getElementById("box-selection");
    const category = document.getElementById("category");
    const feedback = document.getElementById("annotation-feedback");
    const coords = ["x1", "y1", "x2", "y2"].map(id => document.getElementById(id));
    const remove = document.getElementById("delete-box");
    const boxes = JSON.parse(saved.value);
    let origin = null;
    let temporary = null;

    function draw(box, active) {
        const [kind, x1, y1, x2, y2] = box;
        const marker = element("div", undefined, active ? "annotation-box active" : "annotation-box");
        Object.assign(marker.style, {
            left: `${x1 * 100}%`, top: `${y1 * 100}%`,
            width: `${(x2 - x1) * 100}%`, height: `${(y2 - y1) * 100}%`,
        });
        marker.append(element("span", category.options[kind].text));
        overlay.append(marker);
    }

    function redraw() {
        overlay.replaceChildren();
        for (const [index, box] of boxes.entries()) draw(box, selection.value === String(index));
        if (temporary) draw(temporary, true);
    }

    function refresh(selected) {
        selection.replaceChildren(new Option("New box", ""), ...boxes.map(([kind], index) =>
            new Option(`${index + 1}. ${category.options[kind].text}`, String(index))));
        selection.value = selected;
        const box = selected === "" ? null : boxes[Number(selected)];
        if (box) category.value = box[0];
        coords.forEach((input, index) => { input.value = box ? +(box[index + 1] * 100).toFixed(4) : ""; });
        remove.disabled = !box;
        saved.value = JSON.stringify(boxes);
        redraw();
    }

    function addBox(box) {
        if (boxes.length >= 250) {
            feedback.textContent = "The image has reached its 250-box limit.";
            return;
        }
        boxes.push(box);
        refresh(String(boxes.length - 1));
        feedback.textContent = "Box added. Save the review to store the change.";
    }

    document.getElementById("apply-box").addEventListener("click", () => {
        const [x1, y1, x2, y2] = coords.map(input => input.valueAsNumber / 100);
        if (!coords.every(input => Number.isFinite(input.valueAsNumber) && input.validity.valid) ||
            !(x2 > x1 && y2 > y1)) {
            feedback.textContent = "Set a positive box within the image bounds.";
            return;
        }
        const box = [Number(category.value), x1, y1, x2, y2];
        if (selection.value === "") {
            addBox(box);
        } else {
            boxes[Number(selection.value)] = box;
            refresh(selection.value);
            feedback.textContent = "Box updated. Save the review to store the change.";
        }
    });

    remove.addEventListener("click", () => {
        boxes.splice(Number(selection.value), 1);
        refresh("");
        feedback.textContent = "Box removed. Save the review to store the change.";
    });
    selection.addEventListener("change", () => refresh(selection.value));

    function point(event) {
        const rect = board.getBoundingClientRect();
        const bound = value => Math.min(1, Math.max(0, value));
        return [bound((event.clientX - rect.left) / rect.width), bound((event.clientY - rect.top) / rect.height)];
    }

    board.addEventListener("pointerdown", event => {
        if (!event.isPrimary || event.button !== 0) return;
        board.setPointerCapture(event.pointerId);
        origin = point(event);
    });
    board.addEventListener("pointermove", event => {
        if (!origin || !event.isPrimary) return;
        const [x, y] = point(event);
        temporary = [Number(category.value), Math.min(x, origin[0]), Math.min(y, origin[1]),
            Math.max(x, origin[0]), Math.max(y, origin[1])];
        redraw();
    });
    board.addEventListener("pointerup", event => {
        if (!event.isPrimary) return;
        const box = temporary;
        origin = temporary = null;
        if (box && box[3] - box[1] > .003 && box[4] - box[2] > .003) addBox(box);
        else redraw();
    });
    board.addEventListener("pointercancel", () => {
        origin = temporary = null;
        redraw();
    });
    refresh("");
}
