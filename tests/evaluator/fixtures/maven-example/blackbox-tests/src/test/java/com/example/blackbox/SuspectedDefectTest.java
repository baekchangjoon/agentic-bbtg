package com.example.blackbox;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.io.File;
import java.nio.file.Path;
import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.ResultSet;
import java.sql.Statement;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.Tag;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.TestInfo;
import org.junit.jupiter.api.io.TempDir;

/** A test that fails because of a defect of the app: it is marked and runs with the others. */
// bbtg-eval:suspected-defect the contract stores the order name without surrounding spaces; the app keeps them
@Tag("event-process")
@Tag("suspected-defect")
class SuspectedDefectTest {

    private static final long LIMIT_SECONDS = 120;

    @Test
    void theAppStoresTheOrderNameWithoutSurroundingSpaces(@TempDir Path folder, TestInfo info) throws Exception {
        Path database = folder.resolve("orders");

        runApp(database, " order-C ", info);

        assertEquals("order-C", readOrders(database));
    }

    /** Starts the app's jar with the JVM that runs this test and waits for it, at most LIMIT_SECONDS. */
    private static void runApp(Path database, String orderName, TestInfo info) throws Exception {
        Path appJar = Path.of(System.getProperty("basedir"), "..", "app", "target", "app-1.0.jar").normalize();
        Path h2Jar = Path.of(Class.forName("org.h2.Driver").getProtectionDomain().getCodeSource().getLocation().toURI());
        List<String> command = new ArrayList<>();
        command.add(Path.of(System.getProperty("java.home"), "bin", "java").toString());
        String coverageFolder = System.getenv("BBTG_EVAL_COVERAGE_DIR");
        if (coverageFolder != null) {
            String caseName = info.getTestClass().orElseThrow().getName() + "#" + info.getTestMethod().orElseThrow().getName();
            command.add("-javaagent:/opt/jacoco/jacocoagent.jar=destfile=" + Path.of(coverageFolder, caseName + ".exec"));
        }
        command.addAll(List.of("-cp", appJar + File.pathSeparator + h2Jar,
                "com.example.app.Main", database.toString(), orderName));
        Process process = new ProcessBuilder(command)
                .redirectErrorStream(true)
                .redirectOutput(ProcessBuilder.Redirect.DISCARD)
                .start();
        boolean finished = process.waitFor(LIMIT_SECONDS, TimeUnit.SECONDS);
        if (!finished) {
            process.destroyForcibly().waitFor();
        }
        assertTrue(finished, "the app did not end within " + LIMIT_SECONDS + " seconds");
        assertEquals(0, process.exitValue());
    }

    private static String readOrders(Path database) throws Exception {
        try (Connection connection = DriverManager.getConnection("jdbc:h2:file:" + database);
             Statement statement = connection.createStatement();
             ResultSet result = statement.executeQuery("SELECT name FROM orders ORDER BY id")) {
            List<String> names = new ArrayList<>();
            while (result.next()) {
                names.add(result.getString(1));
            }
            return String.join(",", names);
        }
    }
}
