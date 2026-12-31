# Distribution source and license checklist

This checklist applies to binary redistribution. Current Booksys image
publication is private and for the maintainer's own use. The earlier public
releases keep their published source assets.

Historical images that bundled Byparr retain their [GPL notice](../third_party/Byparr-GPL-3.0.txt)
and corresponding-source obligations. Use the source and build instructions
for the exact historical release.

The Dockerfiles include original-code and third-party notices under
`/usr/share/doc/booksys/`. Distribution packages keep their own copyright files.
The source inventory must still be qualified against each exact built artifact.

Before redistributing an image set, apply this checklist:

1. List installed packages and source versions from the exact image. Keep all
   upstream copyright, license and attribution files. Preserve notices for
   fonts and native libraries as well as Python packages.
2. Retain the Booksys Dockerfiles, dependency lock, patches and build instructions
   for the exact release revision. Mark local changes in the source record.
3. For every bundled copyleft binary outside a valid System Library exclusion,
   retain the matching upstream source and distribution patches/build scripts.
   Use the Debian/Ubuntu source package version recorded by `dpkg-query`, not the
   binary version alone. Fetch `.dsc` plus every referenced source/patch archive
   from the distribution archive or snapshot. Verify their checksums. A package
   name, moving upstream URL or hash without downloadable source is insufficient.
4. Keep a manifest mapping each image digest and installed binary/source package
   to the retained source files and notices. Review exclusions individually.
   Missing source or an unresolved redistribution condition blocks that binary's
   release. It does not require changing the license of original MIT code.
5. Make the verified source archives and manifest downloadable without credentials
   next to the image release instructions. Link them from the release and package
   description. Keep source available as long as required by the applicable license.
   Verify anonymous source downloads together with anonymous image pulls.

Use the tagged history for the public releases' source qualification and
verification tools. The source inventory is independent from vulnerability
gates. Never replace a license review with a scanner's inferred SPDX string.

UnRAR `1:7.1.8-1` has its own [full Debian notice](../third_party/unrar-copyright.txt).
The freeware terms allow bundling, but prohibit recreating RAR compression.
Keep the file's other copyright/license sections as well. Do not substitute the
commercial WinRAR trial EULA for the UnRAR source/utility license.
