# Zest: upscaling images

Zest is a web page for upscaling your own images with the upscaling models
Lemonade has downloaded. Lemonade's web UI can only upscale an image it has just
generated; Zest takes any image you give it.

Open `http://<host>:13306`. It starts with the server and needs no setup beyond
one upscaling model:

```fish
pull LSDIR-4x-TheNoise             # clean images
pull NMKD-Siax-CX-200k-TheNoise    # JPEGs
pull RealESRGAN-4xplus-TheNoise    # heavily compressed or noisy images
pull Remacri-4x-TheNoise           # lightly noisy or grainy images
```

## Using it

Drop an image on the page, choose a file, or paste one from the clipboard. JPEG,
PNG, WebP, GIF, TIFF, and BMP work, including transparent, greyscale, 16-bit,
and CMYK images, and photos that rely on an EXIF rotation.

**Model for new images** decides what runs when an image arrives:

- **Auto** inspects the image and runs the one model that suits it. See
  [How Auto chooses](#how-auto-chooses).
- A named model runs that model.
- **All of them** runs every model.

Above the picture, **Results** has a button for each model. One that has not run
shows `＋`; click it to run that model. A ★ marks the model Auto picks for this
image. Click a finished result to show it; the one in view is marked *shown*.
The × beside a result removes it, or cancels it if it has not finished.

The viewer sets the result against whatever **Compare with** names: the
original, or another result.

- **Slider** puts a line between them. Drag it to wipe from one to the other.
- **Side by side** shows the two next to each other. They move and zoom
  together.
- **Blend** fades between them. The slider sets how much of the result goes in.
  Blending a result with **Original** tones it down; blending two models lands
  between their styles.

Hold the name at the top left of the picture, or hold Space, to see the left
image alone; let go and the result is back. Flicking between the two in place
is the quickest way to see what changed. Keys 1 to 9 show a result and F fits
the picture in the window; the **?** button lists them.

Scroll or pinch to zoom, drag to pan, double-click to switch between fitting the
window and 100%. Past 200% the results are drawn pixel for pixel.

The viewer shows compact copies so that large results open at once: a small one
to fit the window, replaced by a full-size one as you zoom in. They are JPEGs
within a grey level or two of the result. Downloads are made from the exact
result, not from these.

The full-size copy of a large result is several megabytes, and of a sharpened
one it can be fifteen. Over a slow connection the small copy stays on screen
while it loads. A copy that fails to load is asked for again a few times; after
that a red note at the bottom right of the picture says so, and a click on it
tries again.

**Download** saves the result in view, or the blend in Blend. Choose PNG, JPEG,
or WebP, and any whole scale from 1× up to what the model produced. A smaller
size is the full result scaled down, which is sharper than upscaling less. A
colour profile in the original is carried over.

The server builds the file, which takes a few seconds for a large PNG, and your
browser then downloads it like any other file: its progress is in the browser's
own download list, and a download cut short by a dropped connection can be
resumed from there for an hour. A 25-megapixel PNG is 30 to 60 MB.

### While it works

Upscaling takes seconds to minutes and restoring details can take half an hour,
so the page always says what the server is doing.

- A panel over the picture names the step, with a bar, the time spent, and an
  estimate of the time left once there is something to base one on. **Cancel**
  stops the work after the step it is on, which can take up to a minute.
- The top of the page says the same in one line whichever image is open; click
  it to go to the image being worked on. The browser tab shows the percentage,
  and a ✓ when something finished while you were looking elsewhere.
- One thing is done at a time. Whatever else you start waits, and says how many
  are ahead of it.
- The work is done on the server, so it carries on if you close the page, and
  the results are there when you come back.
- If the page cannot reach the server, a red bar says so and the page keeps
  trying. If a step has reported nothing for over a minute, the panel says so:
  usually Lemonade is loading a model, which the first step of anything can
  wait several minutes for.

Results stay on the server for 24 hours, so the page shows them again after a
reload or from another machine.

## Restoring details

An upscaling model sharpens what is in the image. Something that covers a few
dozen pixels has too little in it: a face comes out as a smooth mask, a dog as a
plush toy, a bicycle wheel as a grey disc, however good the rest of the picture
looks. **Restore details** fixes those with two more models that Lemonade
already serves:

1. A vision model looks at the upscaled result, says in a sentence or two what
   the photograph shows, and lists what is in it, with a box and a few words
   for each thing: every person, face, animal, vehicle, sign and separate
   object. You do not tell it what to look for.
2. It is then shown each small thing close up and asked whether the upscale went
   visibly wrong there: a melted face, fur like wax, fused spokes. It answers
   straight away first, and thinks it over only if that answer is that nothing
   went wrong. What came out well is left exactly as it was.
3. An image editing model is shown a close-up of each thing that went wrong,
   told what it is, and redraws it sharp. It does this three times, and Zest
   keeps the redraw that best matches the original's pixels.
4. Zest blends each one back over the result and leaves the rest of the image
   alone.

Click **Restore details…** above the picture. It asks:

- **Work on**: which result to work on.
- **What to redraw**: *only what went wrong*, where each thing is checked first
  (step 2), or *every small thing*, which skips the check. The first looks the
  most natural; see [How it is held back](#how-it-is-held-back).
- **Redraws of each thing**: 1, 3 or 5, of which the one closest to the original
  is kept.
- **How much to change**: gentle, normal or strong. See
  [How much of a redraw is let in](#how-much-of-a-redraw-is-let-in).
- **About this picture**: anything you know that the picture is too blurry to
  show. See [Telling it what you know](#telling-it-what-you-know).
- **Redrawn by**: which image editing model, when more than one is downloaded.

While it works, the things it found are outlined on the picture, the one being
checked or redrawn in yellow, and listed beside it with what has become of each
so far.

The new result appears beside the others as, for example, *Real-ESRGAN +
details*, and is shown against the result it was made from. Run it again with
other options and each run is kept under its own name (*+ details 2*), so the
runs can be compared with each other too.

The list beside the picture is headed by what the vision model took the
photograph to show, and names everything that was looked at. Each thing can be
changed afterwards:

- Click one to look at it closely.
- A thing that was drawn more than once shows a small picture of each try
  under its name. The outlined one is in use: the try closest to the
  original's pixels, unless you chose another. Click another to use it
  instead. You know what the people and places looked like and the measure
  does not, so this is the strongest say you have over a likeness, and it
  costs no model calls: the tries were made anyway.
- A redrawn thing has a switch. Off puts the plain upscale back in that spot;
  on brings the redraw back. Use it for a face that drifted from the person, or
  lettering that came out as something else.
- **Again** redraws a thing again. Each redraw comes out differently, so a poor one
  is worth another go. **Redraw** on a thing that was left alone redraws it
  anyway.
- **Outline them in the picture** shows where they all are.

It is slow: a minute or two to list what is in the picture, a few seconds to
half a minute to check each thing, and 45 seconds to redraw one three times. A
group photo of 228×170 pixels with 22 things took sixteen minutes. Run again on
the same result with the same notes, it skips the first step: what the vision
model made of the picture is kept with it.

### Telling it what you know

What gets drawn where the original shows only a smudge is a guess. In a tiny
group photo a face is a dozen pixels, and nothing in those says whether the
person was Chinese or European, twenty or sixty. The editing model then draws
whatever is likeliest to it.

Two things narrow the guess.

- **The picture itself.** The vision model reads any writing in it and takes in
  the clothes and the setting, and describes each thing with that in mind. A
  group photo with a handwritten Chinese caption and the date 1979 was
  described as people in 1970s Chinese clothing photographed for a Hong Kong
  film company, and each face as that of an East Asian man or woman.
- **What you write under *About this picture*.** For example: *Everyone here
  is Chinese. The man seated second from the left is my grandfather, who was
  about sixty.* It is given to the vision model as fact. That model sees the
  whole picture, so it can tell who is second from the left: it works what you
  say into its account of the scene and into the description of the person it
  is about.

A close-up is told only what the thing in it is, in the vision model's words:
*face of a middle-aged Chinese man*. Sharpen's redraw of the whole picture is
told the whole account of the scene when it is redrawn in one go, as a small
picture is. Telling a part of the picture about the scene does harm: told that
a face came from a group of eleven men, the editing model drew a small group of
men around it, and told that a large photo of four people showed four people,
it drew four strangers into each of the 36 parts it was redrawn in, curtain and
all. So a close-up, or a part of a larger picture, is not told the scene; your
notes reach the things in it through their descriptions.

The notes are kept with the picture and offered again the next time. The list
beside a result shows what the vision model made of the picture, *Taken to
show*, and your notes.

Notes also correct what the vision model misreads. On the group photo it took
several heads of dark hair for caps, and Restore details then drew caps;
*nobody is wearing a hat* is the kind of thing to add.

Notes steer what is invented; they do not recover anything. Saying who someone
is does not give them their own face: the editing model does not know your
grandfather, and whether it would draw a well-known person as themselves has
not been tested. Say what they looked like instead: their age, build, hair,
glasses, a beard.

### How it is held back

Redrawing something that was already fine swaps a faithful rendering for an
invented one, and a picture in which everything has been redrawn looks it: the
redrawn things are crisper than what is around them. So four things limit it.

- **Only what went wrong is redrawn.** In a test street scene the check picked
  out the dog and the bicycle and passed the other six things. Measured against
  the true image, those two were the ones redrawing brought much closer to it;
  redrawing the other six had made most of them slightly worse. Shown the same
  things cut from the true images, it called all 18 fine.

  How it is asked matters. Over 73 things in six small test photos, each cut
  from the upscale and from the true photograph, the vision model called these
  damaged:

  | Asked | Upscales | Of them, faces | True photographs | A check took |
  | :--- | ---: | ---: | ---: | ---: |
  | To think it over | 39 of 73 | 14 of 33 | 0 of 73 | 32 s |
  | To answer straight away | 42 of 73 | 18 of 33 | 0 of 73 | 1.2 s |
  | Straight away, then to think if it said nothing was wrong | 49 of 73 | 22 of 33 | 0 of 73 | 13 s |

  Each way caught damage the other missed, and neither took a true
  photograph for damaged, so Zest asks the third way.
- **Of several redraws, the most faithful is kept.** The editing model draws
  something different every time, and on faces the difference is large: over
  five redraws of the same face, the worst was on average half again as far
  from the real face as the best. Each redraw is shrunk back to the original's size and
  compared with the original's pixels, and the closest one is used. Averaged
  over many combinations of redraws of ten test faces, that brought the result
  5% closer to the real faces with three redraws, and no closer with more; on
  things other than faces it made no difference. The gain is small: one full
  run on the group photo scored the same as before (0.197 against 0.195),
  which is within what one run varies by. `ZEST_DETAIL_TRIES` sets how many;
  `1` saves up to a third of the time.
- **A redraw adds only what the original was too coarse to record.** Everything
  as large as one pixel of the original or larger is kept from the upscale:
  shapes, shading, brightness, tint. The redraw supplies the finer detail on
  top, and cannot move or reshape what the photograph shows.
- **A redraw that fails is thrown away.** If one comes back with less detail
  than it went in with, the upscale is kept.

Scored against the true images (LPIPS, lower is closer), over the eight things
in a street scene and the 22 faces in a group photo:

| | Street: redrawn | Score | Group: redrawn | Score |
| :--- | ---: | ---: | ---: | ---: |
| Plain upscale | 0 | 0.257 | 0 | 0.251 |
| Redraw everything found | 8 | 0.240 | 38 | 0.266 |
| Redraw only what went wrong | 2 | 0.229 | 21 | 0.195 |
| The same, best of three redraws | 2 | 0.228 | 21 | 0.197 |

Redrawing every face in the group photo left them further from the real faces
than the plain upscale had, however much better they looked. Held back, it
brought them closer.

### How much of a redraw is let in

There is no setting on the editing model that makes it invent less. It has no
temperature; of what Lemonade passes on, more or fewer steps and more guidance
were each tried, and each took it further from what it was shown, not closer.
What can be chosen is how much of its redraw Zest uses, with **How much to
change**:

- **Gentle** takes only the finest detail from the redraw and keeps the rest
  of the photo. It stays closest to the original, and can leave some of what
  looked wrong: in testing, faces kept a little of their smeared eyes.
- **Normal** takes what the photo was too coarse, or too soft, to hold.
- **Strong** lets the redraw reshape more. It is the crispest and drifts
  furthest.

The same redraws, let in to each degree and scored against the true images
(LPIPS, lower is closer), with how far each moves the pixels from the plain
upscale, in grey levels:

| | Gentle | Normal | Strong |
| :--- | ---: | ---: | ---: |
| Restore details: 8 faces | 0.174 (11) | 0.182 (14) | 0.192 (16) |
| Restore details: a dog and a bicycle | 0.241 (10) | 0.249 (13) | 0.256 (14) |
| Sharpen: a portrait blurred by 2 pixels | 0.211 (5) | 0.196 (6) | 0.196 (6) |

For Restore details, gentle measures closest, because what it keeps is the
photo; normal is the default because gentle leaves visible damage on some
faces. For Sharpen it is gentle that falls short: it leaves the photo soft,
while normal and strong measure alike. `ZEST_DETAIL_STRENGTH` sets which one
the page starts on.

The other ways to hold a result back are after the fact: the switch on each
thing, and Blend against the plain result.

**The detail is invented.** The editing model draws something plausible that
fits the blurred pixels. It is not recovered from them. In testing it gave one
man glasses he never wore and a car a number plate reading `F3R9YCLW`. The less
there was to go on, the more it makes up, and faces drift furthest from the
people they belong to. Lettering that could not be read before will not become
readable; it becomes crisp lettering that may say something else. For a photo
that matters, compare against the original, and use Blend to pull a result back
toward the plain one.

What it never touches:

- **The setting.** Walls, roads, sky and foliage keep the upscaling model's
  rendering, as does everything else that is not listed as a thing. On a photo
  that is small or soft throughout, that shows: redrawn faces stand out sharp
  among smeared clothes and walls. Redrawing the rest means redrawing the whole
  picture, which is what [Sharpen](#sharpening-a-soft-or-small-photo) does.
- **Large things.** Anything over 640 pixels in the result had enough pixels to
  upscale well. Nor anything under 20 pixels, which has too few to go on. If
  large things are soft because the whole photo is, that is what
  [Sharpen](#sharpening-a-soft-or-small-photo) is for.
- **Everything past the 40 smallest things**, in a very crowded image.

It needs these downloaded:

- A Qwen vision model, which is trained to point at things in an image. It is
  asked a question about every thing, so Zest uses the one that answers
  soonest: one served by Gufo, then by llama.cpp, then any other, and one on
  the NPU (FastFlowLM) last, as that is about seven times slower; the
  smallest, where there is a choice. Another vision model can be named in
  `ZEST_DETAIL_FINDER`, if it answers with boxes when asked.
- A model that edits images, such as `Qwen-Image-2.1-Turbo-INT8`. With more
  than one downloaded, Zest uses Qwen-Image unless you choose another on the
  page or name one in `ZEST_DETAIL_PAINTER`.

Both stay loaded afterwards like any Lemonade model, and together hold about
50 GB.

What the vision model makes of a result is kept with the image: another run
on the same result with the same notes, Restore details or Sharpen, starts
straight away instead of looking at the picture for a minute or more first.

Qwen-Image is the default because it stayed closest to the true images.
`Flux-2-Klein-9B-TheNoise` was tried on the same eight street-scene things and
ten faces, three redraws of each, keeping the best as Zest does (LPIPS to the
true image, lower is closer; not the same measurement as the table above):

| | Street things | Faces |
| :--- | ---: | ---: |
| Plain upscale | 0.214 | 0.199 |
| Qwen-Image 2.1 Turbo | 0.185 | 0.172 |
| Flux 2 Klein 9B, given the same instruction | 0.208 | 0.219 |
| Flux 2 Klein 9B, told to change as little as it can | 0.207 | 0.158 |

Given Zest's instruction, Flux draws sharper and invents more: its faces came
out lined and gritty, further from the people than the plain upscale. Told to
change as little as it can, it hardly redraws at all: faces stay soft, which
scores well against a soft photograph from 1927 but restores nothing, and
objects keep their JPEG blocks. Zest gives every editing model the same
instruction, so choosing Flux on the page gets the first of those.

Three things make the redrawing itself work, each found by trying the
alternatives. The editing model is shown each thing as the blurry original, not
as the upscaled version: given the upscaled one, it takes the waxy rendering for
the truth and hands it back unchanged. It is shown that blurry thing set in
its upscaled surroundings: given a blurry close-up alone, it softens the
surroundings too. And every redraw is lined up with what was shown before it is
used. The editing model does not keep a picture exactly in place: a redraw can
come back moved by several pixels or a touch larger, and its detail then sits
beside the photo's own edges as a ghost outline. Zest measures the move and
undoes it. On one stretch of a sharp photo that took a redraw from 882 to 158
by the measure used to choose between redraws (lower is closer to the
original), and removed the outline.

A redraw of something else is not used at all. Zest compares its broad light
and dark with what the editing model was shown: 79 good redraws of things and
whole pictures matched at 0.80 or more (0.95 or more for all but a blurry life
ring drawn as a clear one), and six that drew a whole new scene matched at 0.51
or less, so a redraw below 0.65 is thrown away and that part of the picture
keeps the upscale. Such a redraw is otherwise hard to see: only its fine
detail is let in, so the result looks like the photo with faint strangers'
faces and hands in it.

## Sharpening a soft or small photo

Restore details repairs small things an upscale got wrong and leaves the rest
of the picture alone. Two kinds of photo need more than that:

- One that is **soft all over**, such as a scan of an old print or a picture
  slightly out of focus. It holds less detail than its size. An upscaling model
  enlarges the softness faithfully, and Restore details finds nothing wrong.
- One that is **very small**, such as a thumbnail of a group photo. Nearly
  everything in it is a small thing. Restore details redraws the faces and
  leaves jackets, walls and ground as the upscaling model smeared them, and the
  result does not look like one photograph.

**Sharpen** redraws the whole picture.

Zest measures both when an image arrives. *soft* after the input's description,
above the picture, means its sharpest edges are blurred by about a pixel or
more; a photo in focus measures about half a pixel. *small* means it is under
800 pixels on its longer side. Hover over the description for the figures.
For either, **Sharpen…** carries a ★, as the model Auto picks does.

Click **Sharpen…** above the picture. It asks which result to work on, how many
redraws to make, how much to change, what you know about the picture and which
editing model, as Restore details does. Then:

1. The vision model says what the photograph shows and lists what is in it.
2. The editing model redraws the whole picture in focus. It is shown the
   original, enlarged and as blurry as it is. A small picture is redrawn in
   one go, which is what gives every part of it the same look, and is told
   what it shows. A larger one is redrawn in overlapping parts, joined by a
   short fade in the middle of what they share; each takes in about 500
   pixels of the original each way, more if it is soft, and is brought to
   full size by the upscaling model that made the result.
3. The vision model looks again at the things that redraw had too few pixels
   to draw well: those it gave fewer than about 56 across, such as the faces
   in a crowd. One that still looks wrong is redrawn from a close-up of its
   own, as Restore details would, and then softened until its edges are no
   sharper than the picture around it. Everything else is left as the whole
   picture has it. In testing, a close-up of something that had already come
   out well only drew it differently, and showed as a patch that did not
   match its surroundings.
4. Every redraw keeps the photo's shapes, shading and tone. What it adds is the
   detail finer than a pixel of the original, or finer than its blur if it is
   soft. On a large photo that is already sharp that is very little, and the
   panel says so before you start.

The result appears as, for example, *NMKD Siax + sharpen*, with the same list
beside the picture. *The whole picture* heads it: switch it off to go back to
the plain upscale, or redraw it **Again** for a different rendering of
everything. Under it are the things the vision model found. Most say *With
the whole picture*. On a picture small enough to be redrawn in one go at its
own size, such as a group photo of a few hundred pixels, each of them shows
how each try of the whole picture drew it: if one face or the caption came
out better in another try, click that one. **Redraw** gives a thing a
close-up of its own instead, which can sharpen it but can also make it match
the rest less well, so it has a switch to take the close-up out again.

Choosing a thing's try one by one was also tried automatically: taking each
thing from whichever try is closest to the original over that thing alone.
On a small group photo of 29 people and five other thumbnails it came out no
nearer the true photographs (0.228 for the whole picture as now against 0.229
by LPIPS; 0.126 for the things alone either way), so the try closest over the
whole picture is the one used, and the choice is left to you.

It is quicker than Restore details, as there is little to check: about two
minutes for a group photo of 228×170 pixels, six and a half for one of 29
people at 300×217, a minute and a half for a soft photo of 768×512, four and
a half minutes for a scanned portrait of 991×1609, and five for a sharp photo
of 512×768, which is redrawn in two parts.

Measured two ways against photos whose true appearance is known (LPIPS and
DISTS, lower is closer to the truth).

Three sharp photos were shrunk to a quarter of their size each way, 192×128
pixels, and saved as JPEGs, as a thumbnail would be, and so was a group
photo. Upscaled four times they are back at their true size:

| A small copy of | Enlarged plainly | Plain upscale | Sharpened |
| :--- | ---: | ---: | ---: |
| A portrait | 0.576 / 0.252 | 0.315 / 0.160 | 0.218 / 0.101 |
| Two parrots | 0.384 / 0.249 | 0.174 / 0.152 | 0.137 / 0.088 |
| A lighthouse and its grounds | 0.697 / 0.284 | 0.278 / 0.137 | 0.223 / 0.120 |
| A group photo of 29 people, at 300×217 | 0.492 / 0.222 | 0.322 / 0.167 | 0.185 / 0.104 |

The group photo is the 1927 Solvay conference, whose faces are known: the
sharpened one gives each of them a convincing face, but not their own. Marie
Curie came out as a man. The whole picture is told only what the photograph
shows as a whole; **Redraw** on her face gave it a close-up of its own, told
what the vision model had seen there, "an older woman with white hair", and
she came back as a woman much like herself. What you write under *About this
picture* reaches such close-ups the same way, through those descriptions.

The same three were instead blurred by a radius of 2 pixels at full size and
saved as JPEGs, then upscaled, sharpened, and compared with the sharp photo at
its own size:

| A photo blurred by 2 pixels | Soft input | Plain upscale | Sharpened |
| :--- | ---: | ---: | ---: |
| A portrait | 0.402 / 0.212 | 0.329 / 0.178 | 0.191 / 0.093 |
| Two parrots | 0.239 / 0.187 | 0.163 / 0.167 | 0.120 / 0.086 |
| A lighthouse and its grounds | 0.523 / 0.235 | 0.283 / 0.122 | 0.206 / 0.085 |

All six came out closer to the truth than the plain upscale, the lighthouse
scene included: it is mostly sky, grass and fence, which a redraw of things
alone had left as they were.

What to know:

- **It makes one photograph of it.** A group photo of 228×170 pixels, eleven
  people with faces a dozen pixels across, came out as an even picture: faces,
  jackets, the building behind and the ground all redrawn to the same degree.
  Restore details on the same photo had left sharp faces among smeared
  clothes.
- **The detail is invented**, across the whole picture. In the small portrait
  it drew eyes, lashes and the weave of a straw hat close to the real ones. In
  the lighthouse scene it carried a picket fence on where the upscale had lost
  it, and both times it was run it turned a life ring on that fence into a
  wreath of flowers. On a scanned
  portrait it made a thin moustache fuller than the scan shows. A likeness
  can drift. Compare with the plain result, redraw **Again**, and use Blend to
  ease the whole thing back.
- **Writing comes back as writing, not as what was written.** A handwritten
  caption kept its place and its look, and some characters changed: a date of
  1979 read 1999 in one run. Telling the editing model to leave writing alone
  made no difference.
- **What is out of focus stays so.** A redraw adds nothing coarser than the
  original's pixels, so a blurred background behind a sharp subject is still
  a blurred background.
- **A handful of photos** is all it has been measured on.
- **Its redraw takes room.** The whole picture is kept at full size a second
  time so that it can be switched off later: 56 MB for the scanned portrait,
  1 MB for the small group photo. It counts toward
  `ZEST_KEEP_GB`.

## How Auto chooses

The four models are the same network trained on different data, and what
separates them is the damage they expect in an input. A model trained on
pristine images redraws JPEG blocks and noise in crisp detail. A model trained
on damaged images removes them, and smooths a clean photo it did not need to
repair. So Zest measures the damage and picks accordingly:

| The input is | How Zest can tell | Auto runs |
| :--- | :--- | :--- |
| Clean | Nothing below applies | LSDIR |
| Compressed | A JPEG below quality 97, or any lossy WebP or AVIF | NMKD Siax |
| Heavily compressed | A JPEG below quality 70 | Real-ESRGAN |
| Slightly noisy or grainy | Noise of 1.0 grey level or more in the flattest areas | Remacri |
| Noisy | Noise of 2.2 grey levels or more | Real-ESRGAN |

JPEG quality comes from the file's own tables. For an image that is not a JPEG
now but once was, such as a JPEG re-saved as PNG, Zest recovers the quality from
the pixels: JPEG rounds each 8×8 block's frequency coefficients to multiples of
a step size, and those multiples are still there. This finds compression down to
about quality 90, including in an image cropped off the block grid. It cannot
see compression in an image that was resized afterwards, and resizing also hides
most of the damage.

Hover over the verdict at the top right of a result to see the measurements.
From the shell, `zest --analyze photo.jpg` prints them.

When a model is missing, Auto falls back to the next best one for that kind of
input. A model it does not recognise is offered, but Auto uses it only when
nothing it knows is downloaded.

### How well it works

Measured on eight Kodak reference photos, shrunk to a quarter size, damaged nine
ways, upscaled 4× by each model, and compared with the originals. The score is
LPIPS, a measure of visible difference; lower is better.

| Input | Auto | Real-ESRGAN | Remacri | NMKD Siax | LSDIR | Best per image |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| Clean | 0.174 | 0.253 | 0.210 | 0.175 | 0.165 | 0.164 |
| JPEG quality 95 | 0.199 | 0.227 | 0.250 | 0.194 | 0.227 | 0.194 |
| JPEG quality 85 | 0.228 | 0.249 | 0.299 | 0.228 | 0.342 | 0.225 |
| JPEG quality 75 | 0.261 | 0.267 | 0.338 | 0.258 | 0.404 | 0.255 |
| JPEG quality 60 | 0.287 | 0.287 | 0.381 | 0.289 | 0.463 | 0.284 |
| JPEG quality 40 | 0.315 | 0.315 | 0.422 | 0.324 | 0.519 | 0.312 |
| Noise, 2 grey levels | 0.188 | 0.228 | 0.173 | 0.277 | 0.269 | 0.173 |
| Noise, 5 grey levels | 0.242 | 0.242 | 0.301 | 0.611 | 0.565 | 0.232 |
| Blur, noise and JPEG 50 | 0.328 | 0.328 | 0.494 | 0.342 | 0.551 | 0.323 |
| **Average** | **0.247** | 0.266 | 0.319 | 0.300 | 0.390 | 0.240 |

No single model is safe everywhere: LSDIR is the best on a clean image and the
worst on everything else. Auto comes within 3% of choosing the best model for
every image separately. The thresholds were set on these same photos, so expect
somewhat less on your own.

### Why it does not merge the models' outputs

It was tried. Averaging all four outputs, taking their median, combining one
model's coarse structure with another's fine detail, and choosing a model region
by region were each scored the same way:

| Input | Best single model | Average of all four | Best of the other merges |
| :--- | ---: | ---: | ---: |
| Clean | 0.165 | 0.209 | 0.177 |
| Blur, noise and JPEG 50 | 0.328 | 0.404 | 0.355 |

Every merge lost to the right single model. Each model invents its own fine
texture, the textures do not line up, and averaging cancels them into blur. That
raises the pixel-accuracy score (PSNR) and lowers how real the image looks. On a
damaged input, a merge also lets in the artifacts of whichever models mishandle
it.

Vision language models were tried as well, to classify the input and to judge
the four outputs. As classifiers they failed: a 12B model called six of eight
clean inputs damaged, and a 31B model all eight. As judges they were sound but
coarse. The 31B model never chose an output from a model that had mishandled the
input, and picked one of the two best in 15 of 16 cases, yet it named the single
best in only 4. A judge also needs all four upscales to exist first, then a
20 GB model and most of a minute per image. The measurements above reach the
same decision in half a second, before anything is upscaled.

Blend is in the viewer because blending two results by eye is a matter of taste,
not because it scores better.

## Settings

Environment variables, all optional:

| Variable | Default | Description |
| :--- | :--- | :--- |
| `ZEST_PORT` | `13306` | Port for the page. `off` leaves Zest out. |
| `ZEST_HOST` | *(Lemonade's host)* | Address to listen on. |
| `ZEST_DATA` | `/var/tmp/zest` | Where uploads and results are kept. |
| `ZEST_KEEP_HOURS` | `24` | Results older than this are deleted. |
| `ZEST_KEEP_GB` | `8` | Above this total, the oldest results are deleted first. |
| `ZEST_MAX_UPLOAD_MB` | `64` | Largest file accepted. |
| `ZEST_MAX_OUTPUT_MP` | `200` | Largest result, in megapixels. Limits a 4× input to 12.5 megapixels. |
| `ZEST_CHUNK_PX` | `1536` | Inputs wider or taller than about this are upscaled in pieces. |
| `ZEST_DETAIL_FINDER` | *(the quickest Qwen vision model)* | Vision model that lists what is in a result for [Restore details](#restoring-details). |
| `ZEST_DETAIL_PAINTER` | *(Qwen-Image, else the smallest image editing model)* | Model that redraws each thing, unless another is chosen on the page. |
| `ZEST_DETAIL_TRIES` | `3` | Redraws made of each thing unless another number is chosen on the page. 1 to 8. |
| `ZEST_DETAIL_STRENGTH` | `normal` | How much of each redraw is let in unless chosen on the page: `gentle`, `normal` or `strong`. |
| `ZEST_LEMONADE_URL` | *(this container's server)* | A different Lemonade server to use. |
| `ZEST_LOG` | *(none)* | `debug` logs every request. |

Zest follows `LEMONADE_PORT`, `LEMONADE_HOST` and `LEMONADE_API_KEY` to find and
authenticate to the server. The page itself has no login: anyone who can reach
its port can upscale images and see the results kept there. Publish it only
where you would publish Lemonade without a key.

Results live in the container's own filesystem and are lost when the container
is recreated. Mount a volume at `/var/tmp/zest` to keep them or to keep them off
the Docker storage volume.

## Speed and size

Each model takes about 4 seconds for a small image, 9 seconds for 768×512, and
28 seconds for 1536×1024 on a Strix Halo. Roughly 4 seconds of that is Lemonade
starting the upscaler, which it does for every request.

Lemonade gives one upscale 300 seconds, so Zest sends a large image in
overlapping pieces of about 1536 pixels and cross-fades the joins. The progress
bar counts pieces, and Cancel takes effect between them. A 1700×2600 image is
two pieces and takes a minute and a half; a 12-megapixel photo is six pieces and
about four minutes per model.

One image is upscaled at a time; others wait in line.

## Troubleshooting

**The status at the top right is red.** It says why: Lemonade is not answering,
or no upscaling model is downloaded.

**A result says `failed`.** Hover over it for Lemonade's message, and click it to
try again. `lemonade config set log_level=debug` shows the upscaler's own output
in the container log.

**Faces look melted, or small things look waxy or smeared.** They were too small
for an upscaling model. Use [Restore details](#restoring-details).

**The whole picture is soft, and the result is just as soft, only larger.** The
original holds less detail than its size, and an upscaling model does not add
any. Use [Sharpen](#sharpening-a-soft-or-small-photo).

**After Restore details, the redrawn faces look sharper than the rest of the
picture.** Only the things were redrawn; what is around them is still the plain
upscale. On a small or soft photo that shows. Use
[Sharpen](#sharpening-a-soft-or-small-photo), which redraws all of it evenly.

**A redrawn person looks like someone they could not have been**: the wrong
age, the wrong part of the world. The blur left it open and the editing model
guessed. Say what you know under *About this picture* and run it again; see
[Telling it what you know](#telling-it-what-you-know).

**Restore details says everything is large enough to have upscaled well.** It
only looks at small things. For a soft photo of large ones, use
[Sharpen](#sharpening-a-soft-or-small-photo).

**Restore details or Sharpen will not start.** Its panel says in red which model is
missing.

**A step seems stuck.** The panel over the picture counts the time and says
when a step has gone quiet. The first step that needs a model waits while
Lemonade loads it, which can take minutes. **Cancel** takes effect when the
step it is on ends.

**The page pauses for a few seconds, or a picture or download is slow to arrive,
when Zest is open from another machine.** Zest sends large files: see
[Using it](#using-it) for how the page copes. If you reach the server over
Tailscale, expect a pause of a few seconds whenever Lemonade starts or stops a
model that runs in its own container. Docker adds or removes a network for it,
and Tailscale reconnects every peer when the machine's networks change.

**The result has blocks or speckles the original only hinted at.** The model
suited a cleaner image than this one. Run Real-ESRGAN and compare.

**The result looks smooth or painted.** The opposite: run LSDIR or NMKD Siax.

**The page is not there.** `docker logs lemonade-stand | grep zest` shows its
address, or the error that stopped it. Another program on port 13306 is the
usual cause; set `ZEST_PORT`.
