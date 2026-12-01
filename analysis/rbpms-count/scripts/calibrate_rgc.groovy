#@ String (persist=false) manifestJson
#@ String (persist=false) outJson
#@ Boolean (value=true, persist=false) exitWhenDone

/*
 * Headless Fiji parameter-sweep runner for trial calibration.
 *
 * Uses the exact same segmentation pipeline as count_rgc.groovy (readChannel -> 8-bit scaling ->
 * Niblack -> Gaussian blur -> Otsu -> watershed -> ParticleAnalyzer -> rolling-ball contrast filter),
 * while caching the normalized plane, rolling-ball background, and post-watershed binary mask per
 * (image, channel, radius, sigma) so dozens of parameter combinations run in a single Fiji session.
 *
 * Driven by scripts/calibrate.py. Source images are only ever read.
 */

import ij.ImagePlus
import ij.Prefs
import ij.gui.Roi
import ij.gui.TextRoi
import ij.measure.Calibration
import ij.measure.Measurements
import ij.measure.ResultsTable
import ij.plugin.filter.BackgroundSubtracter
import ij.plugin.filter.EDM
import ij.plugin.filter.ParticleAnalyzer
import ij.process.AutoThresholder
import ij.process.ImageConverter
import ij.process.ImageProcessor
import fiji.threshold.Auto_Local_Threshold
import groovy.json.JsonOutput
import groovy.json.JsonSlurper
import loci.formats.ChannelSeparator
import loci.plugins.util.ImageProcessorReader
import loci.plugins.util.LociPrefs
import java.nio.file.Files
import java.nio.file.StandardCopyOption

Prefs.blackBackground = true

ImagePlus readChannel(File f, int series, int channelIndex) {
    def r = new ImageProcessorReader(new ChannelSeparator(LociPrefs.makeImageReader()))
    try {
        r.setFlattenedResolutions(false)
        r.setId(f.getAbsolutePath())
        r.setSeries(series)
        int c = Math.min(Math.max(channelIndex, 0), Math.max(1, r.getSizeC()) - 1)
        int nz = Math.max(1, r.getSizeZ())
        ImageProcessor acc = null
        for (int z = 0; z < nz; z++) {
            def ip = r.openProcessors(r.getIndex(z, c, 0))[0]
            if (acc == null) { acc = ip; continue }
            int n = acc.getPixelCount()
            for (int i = 0; i < n; i++) {
                float b = ip.getf(i)
                if (b > acc.getf(i)) acc.setf(i, b)
            }
        }
        return new ImagePlus(f.getName(), acc)
    } finally {
        try { r.close() } catch (Throwable ignored) { }
    }
}

ImagePlus buildWatershedMask(ImagePlus tileImp, int radius, double sigma, double dmin, double dmax) {
    def m = tileImp.duplicate()
    if (dmax > dmin) m.getProcessor().setMinAndMax(dmin, dmax)
    new ImageConverter(m).convertToGray8()
    new Auto_Local_Threshold().exec(m, "Niblack", radius, 0.0d, 0.0d, true)
    m.getChannelProcessor().blurGaussian(sigma)
    m.getProcessor().setAutoThreshold(AutoThresholder.Method.Otsu, true)
    m.getProcessor().autoThreshold()
    new EDM().toWatershed(m.getChannelProcessor())
    m.setCalibration(new Calibration())
    return m
}

Roi[] analyzeParticles(ImagePlus maskImp, double minD, double maxD) {
    def m = maskImp.duplicate()
    m.setCalibration(new Calibration())
    m.setOverlay(null)
    double minA = Math.pow(minD / 2.0d, 2) * Math.PI
    double maxA = Math.pow(maxD / 2.0d, 2) * Math.PI
    new ParticleAnalyzer(ParticleAnalyzer.SHOW_OVERLAY_OUTLINES, Measurements.AREA,
                         new ResultsTable(), minA, maxA).analyze(m)
    def ov = m.getOverlay()
    Roi[] rois = ov ? ov.toArray().findAll { !(it instanceof TextRoi) } as Roi[] : new Roi[0]
    m.close()
    return rois
}

def manifest = new JsonSlurper().parseText(new File(manifestJson).getText("UTF-8"))
def images = manifest.images as List
def candidates = manifest.candidates as List

// Initialize per-candidate per-image accumulator: [candIdx: [imgId: [points: []]]]
def out = [:]
candidates.each { c ->
    def perImg = [:]
    images.each { img -> perImg[img.id as String] = [points: []] }
    out[c.index as Integer] = perImg
}

// Group candidates by channel -> (radius, sigma) -> (min_diameter, max_diameter)
def byChannel = candidates.groupBy { (it.channel ?: 1) as int }

images.each { img ->
    String imgId = img.id as String
    File srcFile = new File(img.file as String)
    int series = (img.series ?: 0) as int
    def tiles = img.tiles as List

    byChannel.each { int ch, List chCands ->
        ImagePlus normalized = readChannel(srcFile, series, ch - 1)
        try {
            normalized.resetDisplayRange()
            double dmin = normalized.getProcessor().getMin()
            double dmax = normalized.getProcessor().getMax()

            def byBg = chCands.groupBy { (it.bg_radius ?: 100) as int }
            def bgCache = [:]
            try {
                byBg.keySet().each { int bgR ->
                    def bgIp = normalized.getProcessor().convertToFloat().duplicate()
                    new BackgroundSubtracter().rollingBallBackground(bgIp, bgR, true, false, false, true, true)
                    bgCache[bgR] = new ImagePlus("bg_" + bgR, bgIp)
                }

                // Process tile by tile (or whole image if 1 tile) so large images use identical core logic
                tiles.each { t ->
                    int tx0 = t.x0 as int, ty0 = t.y0 as int, tw = t.w as int, th = t.h as int
                    int cx0 = t.core_x0 as int, cy0 = t.core_y0 as int, cx1 = t.core_x1 as int, cy1 = t.core_y1 as int
                    boolean isRight = t.is_right as boolean, isBottom = t.is_bottom as boolean

                    ImagePlus tileImp
                    if (tiles.size() == 1 && tx0 == 0 && ty0 == 0 && tw == normalized.getWidth() && th == normalized.getHeight()) {
                        tileImp = new ImagePlus("tile", normalized.getProcessor().duplicate())
                    } else {
                        def ip = normalized.getProcessor().duplicate()
                        ip.setRoi(tx0, ty0, tw, th)
                        tileImp = new ImagePlus("tile", ip.crop())
                    }
                    tileImp.setCalibration(new Calibration())

                    try {
                        def byMask = chCands.groupBy { [it.radius as int, (it.sigma as double)] }
                        byMask.each { List maskKey, List maskCands ->
                            int radius = maskKey[0] as int
                            double sigma = maskKey[1] as double
                            ImagePlus maskImp = buildWatershedMask(tileImp, radius, sigma, dmin, dmax)
                            try {
                                def byDiam = maskCands.groupBy { [it.min_diameter as double, it.max_diameter as double] }
                                byDiam.each { List diamKey, List diamCands ->
                                    double minD = diamKey[0] as double
                                    double maxD = diamKey[1] as double
                                    Roi[] rois = analyzeParticles(maskImp, minD, maxD)

                                    // Compute in-core coordinates & per-bg contrast once for this ROI set
                                    def byBgSub = diamCands.groupBy { (it.bg_radius ?: 100) as int }
                                    byBgSub.each { int bgR, List leafCands ->
                                        ImagePlus bgFull = bgCache[bgR]
                                        ImagePlus bgTile
                                        if (tiles.size() == 1 && tx0 == 0 && ty0 == 0 && tw == normalized.getWidth() && th == normalized.getHeight()) {
                                            bgTile = bgFull
                                        } else {
                                            def bip = bgFull.getProcessor().duplicate()
                                            bip.setRoi(tx0, ty0, tw, th)
                                            bgTile = new ImagePlus("bgtile", bip.crop())
                                        }
                                        try {
                                            def coreObjs = []
                                            rois.each { Roi r ->
                                                def c = r.getContourCentroid()
                                                double px = tx0 + c[0], py = ty0 + c[1]
                                                boolean inCore = (px >= cx0 && (isRight ? px <= cx1 : px < cx1)) &&
                                                                 (py >= cy0 && (isBottom ? py <= cy1 : py < cy1))
                                                if (!inCore) return
                                                bgTile.setRoi(r)
                                                double bg = bgTile.getStatistics(Measurements.MEAN).mean
                                                tileImp.setRoi(r)
                                                double mean = tileImp.getStatistics(Measurements.MEAN).mean
                                                double contrast = (bg > 0) ? (mean / bg) : Double.POSITIVE_INFINITY
                                                coreObjs << [px: px, py: py, contrast: contrast]
                                            }
                                            tileImp.killRoi()
                                            bgTile.killRoi()

                                            leafCands.each { cand ->
                                                double minC = cand.min_contrast as double
                                                int idx = cand.index as int
                                                def pts = out[idx][imgId].points
                                                coreObjs.each { obj ->
                                                    if ((obj.contrast as double) >= minC) {
                                                        pts << [Math.round((obj.px as double) * 100.0d) / 100.0d,
                                                                Math.round((obj.py as double) * 100.0d) / 100.0d]
                                                    }
                                                }
                                            }
                                        } finally {
                                            if (bgTile != bgFull) bgTile.close()
                                        }
                                    }
                                }
                            } finally {
                                maskImp.close()
                            }
                        }
                    } finally {
                        tileImp.close()
                    }
                }
            } finally {
                bgCache.values().each { it.close() }
            }
        } finally {
            normalized.close()
        }
    }
}

def outFile = new File(outJson)
outFile.parentFile?.mkdirs()
def tmp = new File(outFile.parentFile, "partial_" + outFile.name)
tmp.setText(JsonOutput.toJson(out), "UTF-8")
Files.move(tmp.toPath(), outFile.toPath(), StandardCopyOption.REPLACE_EXISTING)

if (exitWhenDone) System.exit(0)
