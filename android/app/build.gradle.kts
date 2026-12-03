// Workshop: a Trusted Web Activity (Chrome, full screen) that opens the cloud dashboard.
// The page itself comes from the website, so the app only needs a new build when the address changes.
plugins { id("com.android.application") }

val siteHost = (findProperty("siteHost") as String?) ?: "130-210-33-235.sslip.io"
val vCode = ((findProperty("versionCode") as String?) ?: "1").toInt()
val vName = (findProperty("versionName") as String?) ?: "1.0.$vCode"

android {
    namespace = "com.maniatramco.workshop"
    compileSdk = 36
    defaultConfig {
        applicationId = "com.maniatramco.workshop"
        minSdk = 24
        targetSdk = 36
        versionCode = vCode
        versionName = vName
        manifestPlaceholders["siteHost"] = siteHost
        resValue("string", "launch_url", "https://$siteHost/")
        resValue(
            "string", "asset_statements",
            "[{\\\"relation\\\": [\\\"delegate_permission/common.handle_all_urls\\\"], " +
                "\\\"target\\\": {\\\"namespace\\\": \\\"web\\\", \\\"site\\\": \\\"https://$siteHost\\\"}}]"
        )
    }
    buildTypes {
        release { isMinifyEnabled = false }   // signed after the build with the upload key (kept outside the repo)
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

dependencies {
    implementation("com.google.androidbrowserhelper:androidbrowserhelper:2.5.0")
}
