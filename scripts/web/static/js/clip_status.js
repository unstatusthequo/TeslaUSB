const clipMessages = {
    missing: 'Clip missing. No file was found for this camera.',
    empty: 'Empty clip. The file contains zero bytes.',
    writing: 'The car may still be writing this clip. Reopen it in a moment.',
    unreadable: 'Unreadable clip. TeslaUSB could not read or identify the header.',
    truncated: 'The MP4 looks incomplete. Some video data may be missing.',
    unsupported: 'Unsupported format. Try the original in another player.',
    possibly_encrypted: 'Possibly encrypted. The folder or protection metadata is a clue, but the viewer cannot confirm encryption.',
    recognized: 'The browser cannot play this MP4. Its headers are present, but the codec may be unsupported or the video damaged.',
};

function cameraAngle(videoPath) {
    const stem = videoPath.split('/').pop().toLowerCase().replace(/\.[^.]+$/, '');
    return CAMERA_ANGLES.find(a => stem === a || stem.endsWith('-' + a));
}

function getBasePath(videoPath) {
    const stem = videoPath.replace(/\.[^./]+$/, '');
    const angle = cameraAngle(videoPath);
    return angle ? stem.slice(0, -angle.length).replace(/-$/, '') : stem;
}

function groupOverlayClips(waypoint, waypoints, panel) {
    const groups = new Map();
    function add(wp) {
        const basePath = getBasePath(wp.video_path);
        if (!groups.has(basePath)) groups.set(basePath, {basePath, firstWaypoint: wp, paths: {}});
        const clip = groups.get(basePath);
        const angle = cameraAngle(wp.video_path);
        if (angle) clip.paths[angle] = wp.video_path;
        return clip;
    }
    for (const wp of waypoints) {
        if (wp.video_path) add(wp);
    }
    const selected = add(waypoint);
    let clips = Array.from(groups.values());
    if (panel?.clips) {
        const eventClips = panel.clips.map(paths => {
            const video_path = paths.front || Object.values(paths)[0];
            const clip = groups.get(getBasePath(video_path)) || add({video_path});
            clip.paths = paths;
            clip.panel = panel;
            return clip;
        });
        if (panel.structure === 'events') clips = eventClips;
    }
    return {clips, index: clips.indexOf(selected)};
}

function overlayCameraPath(clip, angle) {
    const separator = clip.basePath.endsWith('/') ? '' : '-';
    return clip.paths[angle] || `${clip.basePath}${separator}${angle}.mp4`;
}

function setOverlayClip(video, clip, path, onMetadata) {
    document.getElementById('overlayDownloadBtn').title = clip.panel?.event ? 'Download ZIP' : 'Download original';
    const status = document.getElementById('clipStatus');
    const encoded = path.split('/').map(encodeURIComponent).join('/');
    const link = status.querySelector('a');
    link.href = '/videos/download/' + encoded;
    status.hidden = true;
    video.onloadedmetadata = onMetadata;
    video.onerror = async function diagnose() {
        if (!video.error || !video.getAttribute('src')) return;
        const networkError = video.error.code === MediaError.MEDIA_ERR_NETWORK;
        let state;
        try {
            const response = await fetch('/videos/clip-status/' + encoded, {
                cache: 'no-store',
                headers: { 'X-Requested-With': 'XMLHttpRequest' },
            });
            if (response.ok) state = (await response.json()).state;
        } catch {
            state = null;
        }
        if (!video.isConnected || video.onerror !== diagnose) return;
        const message = networkError && state === 'recognized'
            ? 'Playback stopped during transfer. Check the connection and retry.'
            : clipMessages[state] || 'Playback failed. Could not check the file. Try again.';
        status.querySelector('span').textContent = message;
        link.hidden = ['missing', 'empty', 'writing'].includes(state);
        status.hidden = false;
    };
    video.src = '/videos/stream/' + encoded;
}
