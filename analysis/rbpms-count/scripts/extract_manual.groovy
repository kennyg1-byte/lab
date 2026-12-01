#@ String (persist=false) manifestJson
#@ String (persist=false) outJson
#@ Boolean (value=true, persist=false) exitWhenDone

/*
 * Headless Fiji helper to extract manual cell counts and coordinates from Fiji/ImageJ
 * annotated images (.tif/.tiff with PointRoi or Overlay ROIs) and .roi / .zip ROI files.
 *
 * Driven by scripts/calibrate.py. Source files are only ever read.
 */

import ij.IJ
import ij.ImagePlus
import ij.gui.PointRoi
import ij.gui.Roi
import ij.gui.TextRoi
import ij.io.RoiDecoder
import groovy.json.JsonOutput
import groovy.json.JsonSlurper
import java.io.ByteArrayOutputStream
import java.io.FileInputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.util.zip.ZipInputStream

List<List<Double>> pointsFromRoi(Roi r) {
    def pts = []
    if (r == null || (r instanceof TextRoi)) return pts
    if (r instanceof PointRoi) {
        def fp = ((PointRoi) r).getFloatPolygon()
        for (int i = 0; i < fp.npoints; i++) {
            pts << [fp.xpoints[i] as double, fp.ypoints[i] as double]
        }
    } else {
        def c = r.getContourCentroid()
        pts << [c[0] as double, c[1] as double]
    }
    return pts
}

Map extractFromZip(File f) {
    def pts = []
    def zis = new ZipInputStream(new FileInputStream(f))
    try {
        def entry
        byte[] buf = new byte[4096]
        while ((entry = zis.getNextEntry()) != null) {
            if (entry.isDirectory() || !entry.name.toLowerCase().endsWith(".roi")) continue
            def baos = new ByteArrayOutputStream()
            int n
            while ((n = zis.read(buf)) > 0) baos.write(buf, 0, n)
            Roi r = new RoiDecoder(baos.toByteArray(), entry.name).getRoi()
            pts.addAll(pointsFromRoi(r))
        }
    } finally {
        zis.close()
    }
    return [manual_count: pts.size(), points: pts, source_kind: "roi_zip",
            width_px: 0, height_px: 0, problem: ""]
}

Map extractFromRoiFile(File f) {
    Roi r = RoiDecoder.open(f.getAbsolutePath())
    if (r == null) {
        return [manual_count: 0, points: [], source_kind: "roi_file",
                width_px: 0, height_px: 0, problem: "Could not decode .roi file"]
    }
    def pts = pointsFromRoi(r)
    return [manual_count: pts.size(), points: pts, source_kind: "roi_file",
            width_px: 0, height_px: 0, problem: ""]
}

Map extractFromImage(File f) {
    ImagePlus imp = IJ.openImage(f.getAbsolutePath())
    if (imp == null) {
        return [manual_count: 0, points: [], source_kind: "none",
                width_px: 0, height_px: 0, problem: "Could not open image in Fiji"]
    }
    try {
        int w = imp.getWidth(), h = imp.getHeight()
        def ov = imp.getOverlay()
        def pts = []
        String kind = "none"

        // 1. Prefer `manual_final` PointRoi written by review_counts.groovy
        if (ov != null) {
            for (Roi r : ov.toArray()) {
                if (r.getName() == "manual_final" && (r instanceof PointRoi)) {
                    pts = pointsFromRoi(r)
                    kind = "manual_final"
                    break
                }
            }
        }
        // 2. Active PointRoi on the image (Multi-point tool saved directly on TIFF)
        if (kind == "none" && (imp.getRoi() instanceof PointRoi)) {
            pts = pointsFromRoi(imp.getRoi())
            kind = "active_point_roi"
        }
        // 3. Any PointRoi(s) in the Overlay
        if (kind == "none" && ov != null) {
            def pointRois = ov.toArray().findAll { it instanceof PointRoi }
            if (pointRois) {
                pointRois.each { pts.addAll(pointsFromRoi(it)) }
                kind = "overlay_point_roi"
            }
        }
        // 4. Non-rejected ROIs in the Overlay
        if (kind == "none" && ov != null) {
            def rois = ov.toArray().findAll { Roi r ->
                !(r instanceof TextRoi) && !(r.getName()?.startsWith("auto_rejected_"))
            }
            if (rois) {
                rois.each { pts.addAll(pointsFromRoi(it)) }
                kind = "overlay_rois"
            }
        }
        // 5. Fallback to a single active non-point ROI
        if (kind == "none" && imp.getRoi() != null) {
            pts = pointsFromRoi(imp.getRoi())
            kind = "active_roi"
        }

        String prob = (kind == "none") ? "No Fiji PointRoi or Overlay ROIs found in image" : ""
        return [manual_count: pts.size(), points: pts, source_kind: kind,
                width_px: w, height_px: h, problem: prob]
    } finally {
        imp.close()
    }
}

def items = new JsonSlurper().parseText(new File(manifestJson).getText("UTF-8"))
def results = []
items.each { item ->
    def f = new File(item.path as String)
    Map res
    try {
        String lower = f.name.toLowerCase()
        if (!f.exists()) {
            res = [manual_count: 0, points: [], source_kind: "missing",
                   width_px: 0, height_px: 0, problem: "File not found: ${f}"]
        } else if (lower.endsWith(".zip")) {
            res = extractFromZip(f)
        } else if (lower.endsWith(".roi")) {
            res = extractFromRoiFile(f)
        } else {
            res = extractFromImage(f)
        }
    } catch (Throwable e) {
        res = [manual_count: 0, points: [], source_kind: "error",
               width_px: 0, height_px: 0, problem: e.getMessage() ?: e.toString()]
    }
    results << ([id: item.id, path: item.path] + res)
}

def outFile = new File(outJson)
outFile.parentFile?.mkdirs()
def tmp = new File(outFile.parentFile, "partial_" + outFile.name)
tmp.setText(JsonOutput.prettyPrint(JsonOutput.toJson(results)), "UTF-8")
Files.move(tmp.toPath(), outFile.toPath(), StandardCopyOption.REPLACE_EXISTING)

if (exitWhenDone) System.exit(0)
