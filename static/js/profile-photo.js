/* Upload / remove the profile photo (patient and staff profile pages). */
(function () {
    var input = document.getElementById('profilePicInput');
    if (!input) return;

    var csrf = document.currentScript.getAttribute('data-csrf');

    function send(url, body, done) {
        fetch(url, { method: 'POST', headers: { 'X-CSRFToken': csrf }, body: body })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (d.success) return location.reload();
                showToast(d.message || done);
            })
            .catch(function () { showToast(done); });
    }

    // Center-crop and shrink in the browser, so phone photos upload quickly.
    input.addEventListener('change', function () {
        var file = input.files[0];
        input.value = '';
        if (!file) return;
        var url = URL.createObjectURL(file);
        var img = new Image();
        img.onload = function () {
            var side = Math.min(img.naturalWidth, img.naturalHeight);
            var canvas = document.createElement('canvas');
            canvas.width = canvas.height = 512;
            var g = canvas.getContext('2d');
            g.fillStyle = '#fff';
            g.fillRect(0, 0, 512, 512);
            g.drawImage(img, (img.naturalWidth - side) / 2, (img.naturalHeight - side) / 2,
                side, side, 0, 0, 512, 512);
            URL.revokeObjectURL(url);
            canvas.toBlob(function (blob) {
                if (!blob) return showToast('Could not read that photo. Try another one.');
                var data = new FormData();
                data.append('profile_pic', blob, 'photo.jpg');
                send('/upload_profile_pic', data, 'Failed to upload profile picture');
            }, 'image/jpeg', 0.9);
        };
        img.onerror = function () {
            URL.revokeObjectURL(url);
            showToast('This device cannot open that file. Please choose a JPG or PNG.');
        };
        img.src = url;
    });

    var remove = document.getElementById('removePhotoBtn');
    if (remove) remove.addEventListener('click', function () {
        if (confirm('Remove your profile photo?')) {
            send('/remove_profile_pic', null, 'Failed to remove profile picture');
        }
    });
})();