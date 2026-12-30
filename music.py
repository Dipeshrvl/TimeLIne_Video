import array
import math
import pathlib
import random
import subprocess
import tempfile
import wave

SR = 44100


def midi_to_hz(m):
	return 440.0 * (2.0 ** ((m - 69) / 12.0))


def generate_music(duration: float, out_path: pathlib.Path, bpm: float = 116.0):
	n_samples = max(SR * 5, int(round(SR * duration)))
	beat = 60.0 / bpm

	random.seed(42)
	buf_l = [0.0] * n_samples
	buf_r = [0.0] * n_samples

	chords = [
		(45, [57, 60, 64, 67]),
		(41, [53, 57, 60, 64]),
		(48, [60, 64, 67, 71]),
		(43, [55, 59, 62, 64]),
	]
	arp_patterns = [
		[69, 72, 76, 79, 76, 72, 81, 79],
		[65, 69, 72, 76, 72, 69, 79, 76],
		[72, 76, 79, 83, 79, 76, 84, 83],
		[67, 71, 74, 79, 74, 71, 81, 79],
	]

	total_beats = int(duration / beat) + 1
	total_bars = (total_beats // 4) + 1

	for bar in range(total_bars):
		c_idx = bar % 4
		bass_midi, chord_notes = chords[c_idx]
		bar_start = bar * 4 * beat
		bar_len = 4 * beat
		s0 = int(bar_start * SR)
		s1 = min(n_samples, int((bar_start + bar_len) * SR))

		energy = 0.65 if bar < 2 else (1.0 if bar < max(3, total_bars - 3) else 0.72)
		freqs = [midi_to_hz(m) for m in chord_notes]
		b_freq = midi_to_hz(bass_midi)

		for i in range(s0, s1):
			t = i / SR
			lt = t - bar_start
			beat_phase = (t % beat) / beat
			pump = 1.0 - 0.55 * math.exp(-beat_phase * 7.5) if bar >= 2 else 1.0
			env = min(1.0, lt / 0.08) * min(1.0, (bar_len - lt) / 0.08)

			pad_l = 0.0
			pad_r = 0.0
			for k, f in enumerate(freqs):
				v1 = math.sin(2.0 * math.pi * f * t) + 0.22 * math.sin(4.0 * math.pi * f * t)
				v2 = math.sin(2.0 * math.pi * (f * 1.0025) * t)
				pan = 0.35 if k % 2 == 0 else 0.65
				pad_l += v1 * (1 - pan) + v2 * pan
				pad_r += v1 * pan + v2 * (1 - pan)
			pad_l *= 0.075 * env * pump * energy
			pad_r *= 0.075 * env * pump * energy

			bass = math.sin(2.0 * math.pi * b_freq * t) + 0.18 * math.sin(4.0 * math.pi * b_freq * t)
			bass *= 0.19 * env * pump * energy

			buf_l[i] += pad_l + bass
			buf_r[i] += pad_r + bass

	total_eighths = int(duration / (beat / 2.0))
	for step in range(total_eighths):
		bar = step // 8
		t0 = step * (beat / 2.0)
		if bar < 1 or t0 > duration - 2.0:
			continue
		pat = arp_patterns[bar % 4]
		note = pat[step % 8]
		if step % 8 == 5 and bar % 2 == 0:
			continue
		f = midi_to_hz(note)
		s0 = int(t0 * SR)
		s1 = min(n_samples, int((t0 + 0.38) * SR))
		pan = 0.32 if (step % 2 == 0) else 0.68
		amp = 0.11 if bar < max(2, total_bars // 2) else 0.135
		for i in range(s0, s1):
			lt = (i - s0) / SR
			env = min(1.0, lt / 0.005) * math.exp(-lt * 9.5)
			tone = math.sin(2.0 * math.pi * f * lt) + 0.25 * math.sin(4.0 * math.pi * f * lt) * math.exp(-lt * 18.0)
			val = tone * env * amp
			buf_l[i] += val * (1.0 - pan * 0.4)
			buf_r[i] += val * (0.6 + pan * 0.4)

	for b in range(total_beats):
		t0 = b * beat
		if t0 < 4.0 or t0 > duration - 2.6:
			continue
		s0 = int(t0 * SR)
		s1 = min(n_samples, int((t0 + 0.22) * SR))
		for i in range(s0, s1):
			lt = (i - s0) / SR
			freq = 44.0 + 78.0 * math.exp(-lt * 34.0)
			env = min(1.0, lt / 0.004) * math.exp(-lt * 16.0)
			k = math.sin(2.0 * math.pi * freq * lt) * env * 0.36
			buf_l[i] += k
			buf_r[i] += k

		if b % 2 == 1 and t0 >= 8.0:
			cs0 = int(t0 * SR)
			cs1 = min(n_samples, int((t0 + 0.14) * SR))
			for i in range(cs0, cs1):
				lt = (i - cs0) / SR
				env = math.exp(-lt * 26.0)
				n = random.random() * 2.0 - 1.0
				bp = n * math.sin(2.0 * math.pi * 1450.0 * lt) * 0.14 * env
				buf_l[i] += bp * 0.9
				buf_r[i] += bp * 1.1

		ht0 = t0 + beat * 0.5
		if ht0 < duration - 2.8:
			hs0 = int(ht0 * SR)
			hs1 = min(n_samples, int((ht0 + 0.06) * SR))
			prev_n = 0.0
			for i in range(hs0, hs1):
				lt = (i - hs0) / SR
				n = random.random() * 2.0 - 1.0
				hp = n - prev_n
				prev_n = n
				env = math.exp(-lt * 55.0)
				h_val = hp * env * 0.045
				buf_l[i] += h_val * 1.05
				buf_r[i] += h_val * 0.95

	pcm = array.array("h")
	fade_in = int(0.8 * SR)
	fade_out = int(2.5 * SR)
	for i in range(n_samples):
		gain = 1.0
		if i < fade_in:
			gain = i / fade_in
		elif i > n_samples - fade_out:
			gain = (n_samples - i) / fade_out
		l = math.tanh(buf_l[i] * gain * 1.15) * 30500.0
		r = math.tanh(buf_r[i] * gain * 1.15) * 30500.0
		pcm.append(int(l))
		pcm.append(int(r))

	out_path.parent.mkdir(parents=True, exist_ok=True)
	with tempfile.TemporaryDirectory() as tmpdir:
		raw_wav = pathlib.Path(tmpdir) / "raw.wav"
		with wave.open(str(raw_wav), "wb") as wf:
			wf.setnchannels(2)
			wf.setsampwidth(2)
			wf.setframerate(SR)
			wf.writeframes(pcm.tobytes())

		cmd = [
			"/usr/bin/ffmpeg", "-y", "-i", str(raw_wav),
			"-af", "lowpass=f=9000,aecho=0.8:0.78:45|90:0.22|0.15,loudnorm=I=-15:TP=-1.5:LRA=9",
			"-t", str(duration), "-c:a", "aac", "-b:a", "192k", str(out_path),
		]
		subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
	return out_path
