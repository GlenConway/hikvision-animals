# hikvision-animals

Goes through the motion recordings on Hikvision cameras, finds the clips with an animal in them, names the animal, and shows the clips on a web page.

## Run it

1. Copy `.env.example` to `.env` and set `CAMERA_PASSWORD`. The camera account needs remote playback permission.
2. `docker compose up -d`
3. Open `http://<docker host>:8090`

Port 8090 has no login, and it can play anything recorded on the cameras. Keep it on the home network.

## Live view

"Live view" on port 8090 opens a page with both cameras, or the one you choose, at full quality and a few seconds behind. The address remembers the choice, so it can be bookmarked. A camera only sends while someone is watching it. It needs a current Chrome, Edge or Safari. It is not on port 8091 or in shared links, so nobody outside can watch.

## Zooming in

Turn the mouse wheel, pinch, double-click or use the + and − buttons, then drag to move around. The keys +, −, 0 and the arrows work too. This works in full screen as well. "Full quality" has the most detail.

## Naming an animal yourself

Open a clip and choose "Name the animal". Your name replaces the model's on the page and in the filters, and it survives a restart. This also works on a clip where the model saw no animal. "Use the model's name" undoes it.

## Sharing it with family

Port 8091 asks for a password. `OWNER_PASSWORD` shows everything. `FAMILY_PASSWORD` shows animal clips only: clips with a person in them, clips marked as wrong and the camera messages are left out, and nothing can be changed. Port 8090 has no login, so never put that one on the internet.

### Sharing with someone who has no password

Signed in on port 8091, open a clip and choose "Share". That makes a link to the clips of that visit, and to nothing else. It works for 30 days. "Stop sharing" ends every link to those clips at once. Anyone who has the link can open it or pass it on, and changing a password does not end it. Clips with a person in them are always left out.

An nginx site for it, with your own name and certificate:

```nginx
server {
    listen 443 ssl;
    server_name wildlife.example.org;
    ssl_certificate     /path/to/fullchain.pem;
    ssl_certificate_key /path/to/privkey.pem;

    location / {
        proxy_pass http://docker-host:8091;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;  # wrong passwords are counted per address
        proxy_read_timeout 180s;                  # copying a clip from a camera can be slow
        proxy_max_temp_file_size 0;
    }
}
```

Signing in needs HTTPS, and lasts 180 days on each device. Changing a password signs out everyone who used it. Five wrong passwords lock an address out for 15 minutes.

## How it works

1. It asks each camera (ISAPI) for new motion events every two minutes, and walks back through older recordings one day at a time. New events are always checked first.
2. It downloads one clip at a time from each camera and finds what moved. Up to 12 full-resolution pictures of the movement are cut out.
3. MegaDetector marks animals, people and vehicles in those pictures. Anything that did not move is ignored, such as a snow-covered car.
4. SpeciesNet names the animal, averaged over the best pictures. It also throws out false alarms such as rain rings in puddles.
5. On the page, animal clips less than five minutes apart are shown as one visit, whichever camera recorded them.
6. Clips with an animal are kept as MP4. Every event keeps a small picture. Opening any other clip copies it from the camera at that moment, for as long as the camera still has it.

Everything runs inside the container. No pictures leave the network.

The image uses an NVIDIA card when it is given one (the host needs the NVIDIA Container Toolkit), and otherwise the processor. The processor copes with new events, but a backlog of thousands takes weeks. PyTorch must stay at 2.14 for GTX 10-series cards.

## Camera behaviour to know about

- A search returns at most 4,000 events, with no sign that more exist. Searches cover one day and are split further if they reach the limit.
- `searchResultPostion` is Hikvision's own spelling.
- Search times are UTC. The page shows the camera's own time, matching the text on the video.
- A camera refuses a second download while one is running, so requests to each camera take turns.
- A refused login is never retried, because repeated failures lock the account. Fix the password and restart the container.

## Settings

See `.env.example`. `CAMERA_PASSWORD_FILE` can point to a Docker secret instead of `CAMERA_PASSWORD`. 

## Stored data

`/srv/hikvision-animals` on the Docker host holds `events.db`, `clips`, `stills`, `small` (1080p copies for phones) and `cache`. Back up the first three. Animal clips are kept until you delete them, so they outlive the recordings on the cameras. Keep `events.db` on a local disk, because SQLite is not safe on a network share. `clips` can go on a share: mount it at `/data/clips`.

## Build

On docker4, from a clone of this repo:

```bash
git pull && sudo ./build-image.sh
```

The script builds and checks the image, then pushes it to `localhost:5000`, the same registry as `kcr.kinsac.com`. It must run on docker4, because Cloudflare refuses layers this large at `kcr.kinsac.com`.

To update docker3 afterwards: `docker compose pull && docker compose up -d`. Each build also has a date-and-commit tag to go back to.

## Tests

`python -m pytest` needs ffmpeg, pytest, httpx, numpy, pillow, starlette and uvicorn.
