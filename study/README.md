# Study 1: can the check-in tell your two hands apart?

A small pilot on one healthy person. The hand you don't normally use is slower and less precise, so it
stands in for "movement got worse", safely. If the check-in can't separate two hands, it has no chance
with early symptoms. If it can, that shows the measurement works. **It does not show that it detects
Parkinson's**: a clumsy healthy hand isn't a hand with Parkinson's.

This folder is separate from the app. Nothing here changes MotorSense.

**Before you start:** decide where you might publish. Some journals want ethics approval *before* data is
collected, even when the only participant is the author. The Journal of Emerging Investigators says so
explicitly ([rules](https://emerginginvestigators.org/submissions/human-subjects-research)).
Data collected first can't be approved afterwards. For a write-up on your own site or for an application,
ask your school whether it has a rule of its own.

## The plan (fixed before looking at any results)

- **Question:** is effective throughput lower with the other hand?
- **Main measure:** effective throughput (`throughput_effective_bps`): speed corrected for how accurately
  the clicks landed, so rushing doesn't look like skill. Everything else is secondary.
- **Amount:** 10 pairs. One pair = one check-in with each hand, back to back. At most one pair a day.
- **Order:** swap which hand goes first each time, so tiredness and warming up affect both equally.
- **Practice:** first do 3 check-ins with each hand labelled `practice`. They're left out, because the
  other hand improves quickly at first.
- **Keep the same:** the mouse, its DPI, Windows' pointer speed, the chair and desk. Choose "Mouse".
- **Speed:** as fast as you can while hitting nearly all the circles.
- **Misses:** if the app says you missed more than 3, go slower from the next one on. One check-in's main
  measure is only good to about 10%, and rushing makes it worse.
- **Don't** stop early because it looks good, add pairs because it doesn't, or redo a bad one. If
  something went wrong (an interruption), write down why before looking at the result.
- **Test:** exact two-sided sign-flip test on the 10 differences. It assumes nothing about their
  distribution; with 10 pairs the smallest possible p is 0.002.

## Analysing it

In MotorSense: Overview > Start a check-in > Export check-ins. Then:

```
pip install matplotlib
python study/analyse.py motorsense-checkins.csv
```

It prints the results and saves `hands.png` next to the CSV. Keep your CSV out of the repository: it's
your health data (`study/*.csv` and `study/*.png` are ignored by git).

Use MotorSense 0.5.7 or later: before that, an accidental double-click counted as a movement and distorted the
score. (Found and fixed before the experiment started; older check-ins are worked out again.)

## A second test: would it notice a known change?

`python study/sensitivity.py` needs no extra recording. It shuffles your real days into 40 imaginary 90-day
histories, slows your movements by a known amount from day 60, and runs the app's own trend analysis. It reports
how often the change was noticed, how soon, and how often there was a false alarm with no change. It reads your
data without changing it.

It's an engineering check, not medical evidence: the slowdown is invented, and shuffled days are steadier than real
weeks, so expect more false alarms and slower detection in real life.

## What it can and can't say

- One person, so it says nothing about people in general.
- You know which hand you're using, so the test isn't blind.
- The two hands differ in practice as well as ability.

## Related work to read first

- Gajos et al. (2020), *Computer Mouse Use Captures Ataxia and Parkinsonism, Enabling Accurate Measurement
  and Detection*, Movement Disorders ([doi:10.1002/mds.27915](https://doi.org/10.1002/mds.27915)). **The
  closest work to the check-in**: a mouse-clicking test (Hevelius) used with 46 people with parkinsonism, 95
  with ataxia and 29 controls. Parkinsonism against controls: sensitivity 0.91, specificity 1.00, in a small sample.
- Giancardo et al. (2016), *Computer keyboard interaction as an indicator of early Parkinson's disease*,
  Scientific Reports, with its 2018 correction ([paper](https://dspace.mit.edu/handle/1721.1/107777),
  [correction](https://pmc.ncbi.nlm.nih.gov/articles/PMC6191416/)): key hold times, AUC 0.81.
- Parab, Boster & Washington (2023), *Parkinson Disease Recognition Using a Gamified Website*, JMIR Formative
  Research ([doi:10.2196/49898](https://doi.org/10.2196/49898)): tracing shapes with a mouse and tapping keys, 31 people.
  It also cites work that followed ordinary typing at home (neuroQWERTY).

So neither a mouse test nor watching everyday computer use is new. What MotorSense combines, and what a proper
literature search still has to check: everyday mouse and touchpad movement *and* rest tremor on the touchpad,
compared with the person's own past, with everything kept on their computer.
