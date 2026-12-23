/* Setup, step 2: shows the chosen photo before it is sent. */
(function () {
    'use strict';

    var photo = document.getElementById('photo');
    var shown = null;
    document.getElementById('avatar').addEventListener('change', function () {
        if (shown) URL.revokeObjectURL(shown);
        shown = this.files[0] ? URL.createObjectURL(this.files[0]) : null;
        photo.style.backgroundImage = shown ? 'url("' + shown + '")' : '';
        photo.classList.toggle('has-picture', !!shown);
    });
})();
