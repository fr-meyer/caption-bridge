"use strict";
const vm = require("node:vm");
const assert = require("node:assert/strict");
const [clientSrc, scripts] = JSON.parse(require("node:fs").readFileSync(0, "utf8"));

function page() {
    // No samples or typed arrays. Only lengths, nominal byte counts and identity.
    class Size {
        static BYTES_PER_ELEMENT = 4;
        static from({length}) { return new Size(length); }  // Never call the tone generator.
        constructor(length) {
            this.length = length;
            this.byteOffset = 0;
            this.buffer = {byteLength: 4 * length};
        }
        slice() { return new Size(this.length); }
        every() { return true; } // No signal values. Pitch and PCM validation are out of scope.
    }
    let ms = 0, next = 0, event = "success", terminated = 0, late = 0;
    const timers = new Map();
    class FakeWorker {
        constructor(path) { assert.equal(path, "/wsola-worker.js"); }
        terminate() { this.stopped = true; terminated++; }
        postMessage({id, epoch, clipId, rate, pcm}) {
            const reply = this.onmessage;
            queueMicrotask(() => {
                if (this.stopped) late++;
                if (event === "timeout") {
                    const {callback, due} = timers.values().next().value;
                    ms = due;
                    callback();
                    return;
                }
                ms += 17;
                if (event === "error") return this.onerror();
                const length = event === "invalid" ? 1 : Math.floor(pcm.length / rate);
                reply({data: {id, epoch, clipId, pcm: new Size(length)}});
            });
        }
    }
    const ctx = vm.createContext({
        Worker: FakeWorker, Float32Array: Size,
        performance: {now: () => {
            if (event === "observation" && ms > 0) throw Error("observation_failed");
            return ms;
        }},
        setTimeout(callback, delay) {
            timers.set(++next, {callback, due: ms + delay});
            return next;
        },
        clearTimeout(token) { timers.delete(token); },
        HTMLMediaElement: class {}, navigator: {mediaDevices: {}}
    });
    vm.runInContext('globalThis.window = globalThis; Math.sin = () => {throw Error("signal forbidden")};', ctx);
    vm.runInContext(clientSrc, ctx);
    const [setup, measure, cancel] = scripts.map(code => vm.runInContext("(" + code + ")", ctx));
    setup();
    const observer = new ctx.CaptionSpeedTransformClient(() => {throw Error("unexpected work")});
    function assertClean() {
        const {usedBytes, reservations} = observer.memorySnapshot().budget;
        assert.equal(usedBytes, 0, "unreleased tracked bytes");
        assert.equal(reservations, 0);
        assert.equal(ctx.audioApiCalls, 0);
        assert.equal(timers.size, 0);
        return {terminated, late};
    }
    return {measure, cancel, assertClean, fail: value => {event = value;}};
}

async function main() {
    const run = page();
    // A leaked reservation used to prevent the third cancellation probe from starting.
    for (let pass = 1; pass <= 3; pass++) {
        for (const rate of [1.15, 1.3]) {
            const r = await run.measure(rate);
            assert.equal(r.wall_ms_including_worker_startup, 17);
            assert.equal(r.active_job, false);
            assert.equal(r.worker_terminated, 1);
            assert.equal(r.output_samples, Math.floor(48000 / rate));
            run.assertClean();
        }
        const r = await run.cancel();
        assert.equal(r.active_job, false);
        assert.equal(r.outcome, "AbortError");
        assert.deepEqual(run.assertClean(), {terminated: pass * 3, late: pass});
    }
    for (const [event, reason] of [
        ["timeout", "transform_timeout"], ["error", "transform_failed"],
        ["invalid", "transform_rejected"], ["observation", "observation_failed"],
    ]) {
        const failed = page();
        failed.fail(event);
        await assert.rejects(failed.measure(1.3), error => error.message === reason);
        assert.equal(failed.assertClean().terminated, 1);
    }
}
main().catch(error => {console.error(error); process.exitCode = 1;});
