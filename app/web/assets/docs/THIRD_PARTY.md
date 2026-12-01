# API documentation assets

The local bundles are extracted without modification from the published npm archives.
The responses declare SHA-384 subresource integrity values for the third-party
scripts and stylesheet. The files are served by LectureAI at runtime.

- [Swagger UI 5.36.0](https://github.com/swagger-api/swagger-ui/releases/tag/v5.36.0), Apache-2.0. [Published archive](https://registry.npmjs.org/swagger-ui-dist/-/swagger-ui-dist-5.36.0.tgz)
  - npm archive integrity `sha512-Lt6/Kb0gXmLdiabLhvso4VdJP9V7qJWB0zh0gzeXUV3+CMOTzMmvpJRSXN7EAjfwixwmoi9ezDbLHiexC7lA9A==`
  - Upstream `LICENSE`, `NOTICE` and bundle license are included.
- [Redoc 2.5.3](https://github.com/Redocly/redoc/releases/tag/v2.5.3), MIT. [Published archive](https://registry.npmjs.org/redoc/-/redoc-2.5.3.tgz)
  - npm archive integrity `sha512-bBbat+Sx6xKWdyoCGTtA0BWeTEW9Vs4VnEja7q7ZLOk4IM7cHQLrf+kDxWF6dKeKxT8kOBnoy/OsNXCeLttpyQ==`
  - Upstream `LICENSE`, bundle license and bundled worker license are included.

When updating an asset, verify the archive integrity against the npm registry,
keep the upstream license files, and update the versioned URL and SHA-384
integrity value declared in `app/api/docs.py`.
