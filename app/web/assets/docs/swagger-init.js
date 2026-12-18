"use strict";

const mount = document.getElementById("swagger-ui");
window.ui = SwaggerUIBundle({
    url: mount.dataset.schema,
    dom_id: "#swagger-ui",
    oauth2RedirectUrl: window.location.origin + mount.dataset.oauthRedirect,
    layout: "BaseLayout",
    deepLinking: true,
    showExtensions: true,
    showCommonExtensions: true,
    persistAuthorization: false,
    queryConfigEnabled: false,
    validatorUrl: null,
    presets: [SwaggerUIBundle.presets.apis],
});
